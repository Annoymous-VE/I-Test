import asyncio
import json
import logging
import os
import re
from typing import Optional

import httpx
from dotenv import load_dotenv

from schemas.contacts import DecisionMakerContact, EmailStatus, LeadContacts

load_dotenv()

logger = logging.getLogger(__name__)

SERPER_URL = "https://google.serper.dev/search"
GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
TOMBA_BASE_URL = "https://api.tomba.io/v1"
HUNTER_EMAIL_FINDER_URL = "https://api.hunter.io/v2/email-finder"
APOLLO_PEOPLE_MATCH_URL = "https://api.apollo.io/api/v1/people/match"
FULLENRICH_BULK_URL = "https://app.fullenrich.com/api/v2/contact/enrich/bulk"

# Tomba free tier enforces ~1 req/sec; keep a safe sequential gap between requests.
TOMBA_PACE_SECONDS = 1.2
# FullEnrich bulk enrichment runs asynchronously (typically 30-90s per batch).
FULLENRICH_POLL_INTERVAL_SECONDS = 15.0
FULLENRICH_MAX_WAIT_SECONDS = 180.0
FULLENRICH_BATCH_SIZE = 100
FULLENRICH_TERMINAL_STATUSES = {
    "FINISHED",
    "CREDITS_INSUFFICIENT",
    "CANCELED_CREDITS_EXHAUSTED",
    "FAILED",
    "CANCELED",
}

DECISION_MAKER_TITLES = (
    "CEO", "Founder", "Co-Founder", "COO", "CTO",
    "VP Engineering", "VP Operations", "Head of Operations", "Head of Engineering",
)


def _split_name(full_name: str) -> tuple[str, str]:
    """Split a full name into (first_name, last_name)."""
    parts = [p for p in (full_name or "").strip().split() if p]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], parts[-1]


def _normalize_linkedin_url(raw: Optional[str]) -> Optional[str]:
    """Normalize LinkedIn URLs (including Tomba shorthand like 'in/john-doe')."""
    if not raw:
        return None
    text = raw.strip()
    if text.startswith("in/"):
        return f"https://www.linkedin.com/{text}"
    if "linkedin.com/in/" in text.lower():
        return text if text.startswith("http") else f"https://{text}"
    return None


def _tomba_headers(api_key: Optional[str] = None, api_secret: Optional[str] = None) -> Optional[dict[str, str]]:
    """Build Tomba auth headers or return None if either credential is missing."""
    key = api_key or os.getenv("TOMBA_API_KEY")
    secret = api_secret or os.getenv("TOMBA_API_SECRET")
    if not key or not secret:
        return None
    return {
        "X-Tomba-Key": key.strip(),
        "X-Tomba-Secret": secret.strip(),
        "Content-Type": "application/json",
    }


def _map_email_status(raw_status: Optional[str]) -> EmailStatus:
    """Normalize provider verification status strings to our fixed EmailStatus literal."""
    val = (raw_status or "").strip().lower()
    if val in ("valid", "deliverable"):
        return "valid"
    if val in ("accept_all", "accept-all", "risky", "catch_all"):
        return "accept_all"
    if val:
        return "unverified"
    return "not_found"


async def discover_decision_makers_serper(
    company_name: str,
    domain: str,
    max_people: int = 2,
    serper_key: Optional[str] = None,
    groq_key: Optional[str] = None,
    model: Optional[str] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> list[DecisionMakerContact]:
    """Find top current decision makers via Serper LinkedIn search + Groq filtering."""
    s_key = serper_key or os.getenv("SERPER_API_KEY")
    g_key = groq_key or os.getenv("GROQ_API_KEY")
    groq_model = model or os.getenv("PRIMARY_LLM_MODEL", "llama-3.3-70b-versatile")
    if not s_key or not company_name:
        return []

    query = (
        f'site:linkedin.com/in "{company_name}" '
        '("CEO" OR "Founder" OR "Co-Founder" OR "COO" OR "CTO" OR "VP Operations" OR "VP Engineering")'
    )

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=20.0)
    try:
        resp = await http.post(
            SERPER_URL,
            headers={"X-API-KEY": s_key, "Content-Type": "application/json"},
            json={"q": query, "num": 8},
        )
        if resp.status_code != 200:
            logger.warning("[contacts:serper] %s HTTP %d", domain, resp.status_code)
            return []
        organic = [
            {
                "title": item.get("title", ""),
                "snippet": item.get("snippet", ""),
                "url": item.get("link", ""),
            }
            for item in resp.json().get("organic", [])
            if "linkedin.com/in/" in (item.get("link") or "").lower()
        ]
        if not organic:
            return []

        # Use Groq to pick clean, current decision makers and ignore former employees.
        if g_key:
            prompt = (
                f"Pick up to {max_people} CURRENT senior decision makers at '{company_name}' ({domain}) "
                "from the LinkedIn search results below.\n"
                "Prioritize: Founder/Co-Founder, CEO, COO, CTO, VP Operations, VP Engineering, Head of Operations.\n"
                "Exclude anyone clearly listed as former/ex/past employee or at a different company.\n"
                f"Results:\n{json.dumps(organic, ensure_ascii=False)}\n\n"
                'Return strict JSON: {"people": [{"full_name": "...", "title": "...", "linkedin_url": "..."}]}'
            )
            g_resp = await http.post(
                GROQ_CHAT_URL,
                headers={"Authorization": f"Bearer {g_key}", "Content-Type": "application/json"},
                json={
                    "model": groq_model,
                    "temperature": 0.0,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": "Return only valid JSON matching the requested schema."},
                        {"role": "user", "content": prompt},
                    ],
                },
            )
            if g_resp.status_code == 200:
                raw_people = json.loads(g_resp.json()["choices"][0]["message"]["content"]).get("people", [])
                people: list[DecisionMakerContact] = []
                for p in raw_people[:max_people]:
                    full_name = str(p.get("full_name") or "").strip()
                    if not full_name:
                        continue
                    first, last = _split_name(full_name)
                    people.append(
                        DecisionMakerContact(
                            full_name=full_name,
                            first_name=first,
                            last_name=last,
                            title=str(p.get("title") or "").strip(),
                            linkedin_url=_normalize_linkedin_url(p.get("linkedin_url")),
                        )
                    )
                if people:
                    return people

        # Simple fallback parser if Groq is missing or fails.
        fallback_people: list[DecisionMakerContact] = []
        for item in organic[:max_people]:
            head = re.split(r"\s[-|–]\s", item["title"])[0].strip()
            if not head:
                continue
            first, last = _split_name(head)
            fallback_people.append(
                DecisionMakerContact(
                    full_name=head,
                    first_name=first,
                    last_name=last,
                    title=item["title"],
                    linkedin_url=_normalize_linkedin_url(item["url"]),
                )
            )
        return fallback_people
    except Exception as exc:
        logger.warning("[contacts:serper] %s error: %s", domain, exc)
        return []
    finally:
        if owns_client:
            await http.aclose()


async def tomba_domain_search(
    domain: str,
    max_people: int = 2,
    client: Optional[httpx.AsyncClient] = None,
) -> tuple[list[DecisionMakerContact], bool]:
    """
    Fallback decision-maker discovery via Tomba GET /v1/domain-search.
    Returns (contacts, rate_limited).
    """
    headers = _tomba_headers()
    if not headers or not domain:
        return [], False

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=20.0)
    try:
        resp = await http.get(
            f"{TOMBA_BASE_URL}/domain-search",
            headers=headers,
            params={"domain": domain, "department": "executive", "limit": 5},
        )
        if resp.status_code == 429:
            logger.warning("[contacts:tomba] rate-limited (429) on domain-search for %s", domain)
            return [], True
        if resp.status_code != 200:
            logger.debug("[contacts:tomba] domain-search %s HTTP %d", domain, resp.status_code)
            return [], False

        emails = ((resp.json().get("data") or {}).get("emails") or [])
        people: list[DecisionMakerContact] = []
        for item in emails:
            full_name = (
                item.get("full_name")
                or f"{item.get('first_name') or ''} {item.get('last_name') or ''}".strip()
            )
            if not full_name:
                continue
            first, last = _split_name(full_name)
            ver = item.get("verification") or {}
            email = (item.get("email") or "").strip() or None
            people.append(
                DecisionMakerContact(
                    full_name=full_name,
                    first_name=item.get("first_name") or first,
                    last_name=item.get("last_name") or last,
                    title=str(item.get("position") or "").strip(),
                    linkedin_url=_normalize_linkedin_url(item.get("linkedin")),
                    email=email,
                    email_status=_map_email_status(ver.get("status")) if email else "not_found",
                    email_source="tomba_domain_search" if email else None,
                    confidence=item.get("confidence"),
                )
            )
            if len(people) >= max_people:
                break
        return people, False
    except Exception as exc:
        logger.debug("[contacts:tomba] domain-search %s error: %s", domain, exc)
        return [], False
    finally:
        if owns_client:
            await http.aclose()


async def tomba_find_email(
    domain: str,
    contact: DecisionMakerContact,
    client: Optional[httpx.AsyncClient] = None,
) -> tuple[DecisionMakerContact, bool]:
    """
    Primary email lookup via Tomba v1:
    1. GET /v1/linkedin?url=... when a LinkedIn profile URL exists
    2. else GET /v1/email-finder?domain=...&first_name=...&last_name=...
    Returns (updated_contact, rate_limited).
    """
    headers = _tomba_headers()
    if not headers or contact.email:
        return contact, False

    if contact.linkedin_url:
        endpoint = f"{TOMBA_BASE_URL}/linkedin"
        params = {"url": contact.linkedin_url, "enrich_mobile": "false"}
        source_name = "tomba_linkedin"
    elif domain and contact.first_name and contact.last_name:
        endpoint = f"{TOMBA_BASE_URL}/email-finder"
        params = {
            "domain": domain,
            "first_name": contact.first_name,
            "last_name": contact.last_name,
            "enrich_mobile": "false",
        }
        source_name = "tomba_email_finder"
    else:
        return contact, False

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=20.0)
    try:
        resp = await http.get(endpoint, headers=headers, params=params)
        if resp.status_code == 429:
            logger.warning("[contacts:tomba] rate-limited (429) for %s", contact.full_name)
            return contact, True
        if resp.status_code != 200:
            logger.debug("[contacts:tomba] %s HTTP %d for %s", source_name, resp.status_code, contact.full_name)
            return contact, False

        data = resp.json().get("data") or {}
        email = (data.get("email") or "").strip() or None
        if not email:
            return contact, False

        ver = data.get("verification") or {}
        return (
            contact.model_copy(
                update={
                    "email": email,
                    "email_status": _map_email_status(ver.get("status")),
                    "email_source": source_name,
                    "confidence": data.get("score") or data.get("confidence") or contact.confidence,
                    "linkedin_url": contact.linkedin_url or _normalize_linkedin_url(data.get("linkedin")),
                    "title": contact.title or str(data.get("position") or "").strip(),
                }
            ),
            False,
        )
    except Exception as exc:
        logger.debug("[contacts:tomba] error for %s: %s", contact.full_name, exc)
        return contact, False
    finally:
        if owns_client:
            await http.aclose()


async def tomba_find_phone(
    contact: DecisionMakerContact,
    client: Optional[httpx.AsyncClient] = None,
) -> tuple[DecisionMakerContact, bool]:
    """Optional phone lookup via Tomba GET /v1/phone-finder (5 credits per hit)."""
    headers = _tomba_headers()
    if not headers or contact.phone:
        return contact, False

    if contact.email:
        params = {"email": contact.email}
    elif contact.linkedin_url:
        params = {"linkedin": contact.linkedin_url}
    else:
        return contact, False

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=20.0)
    try:
        resp = await http.get(f"{TOMBA_BASE_URL}/phone-finder", headers=headers, params=params)
        if resp.status_code == 429:
            logger.warning("[contacts:tomba] rate-limited (429) on phone-finder for %s", contact.full_name)
            return contact, True
        if resp.status_code != 200:
            return contact, False

        data = resp.json().get("data") or {}
        phone = data.get("intl_format") or data.get("e164_format") or data.get("local_format")
        if not phone:
            return contact, False

        return (
            contact.model_copy(
                update={
                    "phone": str(phone).strip(),
                    "phone_type": str(data.get("line_type") or "unknown").upper(),
                    "phone_source": "tomba_phone_finder",
                }
            ),
            False,
        )
    except Exception as exc:
        logger.debug("[contacts:tomba] phone-finder error for %s: %s", contact.full_name, exc)
        return contact, False
    finally:
        if owns_client:
            await http.aclose()


async def hunter_find_email(
    domain: str,
    contact: DecisionMakerContact,
    api_key: Optional[str] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> DecisionMakerContact:
    """Fallback 1: Hunter.io GET /v2/email-finder (called only if Tomba misses or hits 429)."""
    key = api_key or os.getenv("HUNTER_API_KEY")
    if not key or contact.email or not domain or not contact.first_name or not contact.last_name:
        return contact

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=20.0)
    try:
        resp = await http.get(
            HUNTER_EMAIL_FINDER_URL,
            params={
                "domain": domain,
                "first_name": contact.first_name,
                "last_name": contact.last_name,
                "api_key": key,
            },
        )
        if resp.status_code != 200:
            logger.debug("[contacts:hunter] HTTP %d for %s", resp.status_code, contact.full_name)
            return contact

        data = resp.json().get("data") or {}
        email = (data.get("email") or "").strip() or None
        if not email:
            return contact

        ver = data.get("verification") or {}
        return contact.model_copy(
            update={
                "email": email,
                "email_status": _map_email_status(ver.get("status")),
                "email_source": "hunter",
                "confidence": data.get("score") or contact.confidence,
            }
        )
    except Exception as exc:
        logger.debug("[contacts:hunter] error for %s: %s", contact.full_name, exc)
        return contact
    finally:
        if owns_client:
            await http.aclose()


async def apollo_match_person(
    domain: str,
    contact: DecisionMakerContact,
    api_key: Optional[str] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> DecisionMakerContact:
    """Fallback 2 (optional): Apollo people/match; fails softly if free key lacks reveal access."""
    key = api_key or os.getenv("APOLLO_ENRICH_API_KEY")
    if not key or contact.email or not contact.first_name or not contact.last_name:
        return contact

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=20.0)
    try:
        resp = await http.post(
            APOLLO_PEOPLE_MATCH_URL,
            headers={"X-Api-Key": key, "Content-Type": "application/json"},
            json={
                "first_name": contact.first_name,
                "last_name": contact.last_name,
                "domain": domain,
                "linkedin_url": contact.linkedin_url,
            },
        )
        if resp.status_code in (401, 403):
            logger.debug("[contacts:apollo] access denied (HTTP %d); skipping Apollo fallback", resp.status_code)
            return contact
        if resp.status_code != 200:
            return contact

        person = resp.json().get("person") or {}
        email = (person.get("email") or "").strip() or None
        if not email:
            return contact

        return contact.model_copy(
            update={
                "email": email,
                "email_status": _map_email_status(person.get("email_status")),
                "email_source": "apollo",
                "linkedin_url": contact.linkedin_url or _normalize_linkedin_url(person.get("linkedin_url")),
                "title": contact.title or str(person.get("title") or "").strip(),
            }
        )
    except Exception as exc:
        logger.debug("[contacts:apollo] error for %s: %s", contact.full_name, exc)
        return contact
    finally:
        if owns_client:
            await http.aclose()


def _extract_fullenrich_phone(contact_payload: dict) -> tuple[Optional[str], Optional[str]]:
    """Pick the best phone number and line type from a FullEnrich contact_info payload."""
    # Prefer FullEnrich's top ownership-checked pick (dict in v2, string in some older shapes).
    most_probable = contact_payload.get("most_probable_phone")
    if isinstance(most_probable, dict):
        number = str(most_probable.get("number") or "").strip()
        if number:
            line_type = str(most_probable.get("line_type") or most_probable.get("type") or "").strip().upper()
            return number, line_type or "MOBILE"
    elif isinstance(most_probable, str) and most_probable.strip():
        return most_probable.strip(), "MOBILE"

    # Fall back to phones[] while skipping confirmed ownership mismatches.
    phones = contact_payload.get("phones") or []
    best_number: Optional[str] = None
    best_type: Optional[str] = None
    for entry in phones:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("ownership_match") or "").strip().upper() == "MISMATCH":
            continue
        number = str(entry.get("number") or "").strip()
        if not number:
            continue
        line_type = str(entry.get("line_type") or entry.get("type") or "").strip().upper() or "UNKNOWN"
        if line_type == "MOBILE":
            return number, line_type
        if not best_number:
            best_number = number
            best_type = line_type

    return best_number, best_type


async def fullenrich_find_phones_batch(
    leads: list[LeadContacts],
    api_key: Optional[str] = None,
    poll_interval_sec: float = FULLENRICH_POLL_INTERVAL_SECONDS,
    max_wait_sec: float = FULLENRICH_MAX_WAIT_SECONDS,
    client: Optional[httpx.AsyncClient] = None,
) -> int:
    """
    Batch phone enrichment via FullEnrich API v2 (POST bulk + GET polling).
    Only submits decision makers missing a phone number (0 credits charged on misses).
    Mutates LeadContacts in place and returns the count of newly found phone numbers.
    """
    key = (api_key or os.getenv("FULLENRICH_API_KEY") or "").strip()
    if not key:
        logger.warning("[contacts:fullenrich] FULLENRICH_API_KEY not set; skipping phone enrichment")
        return 0

    targets: list[tuple[int, int, LeadContacts, DecisionMakerContact]] = []
    for lead_idx, lead in enumerate(leads):
        for dm_idx, dm in enumerate(lead.decision_makers):
            if dm.phone:
                continue
            has_linkedin = bool(dm.linkedin_url)
            has_name_and_domain = bool(dm.first_name and dm.last_name and lead.domain)
            if has_linkedin or has_name_and_domain:
                targets.append((lead_idx, dm_idx, lead, dm))

    if not targets:
        return 0

    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    found_count = 0
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=30.0)

    try:
        for start in range(0, len(targets), FULLENRICH_BATCH_SIZE):
            chunk = targets[start : start + FULLENRICH_BATCH_SIZE]
            payload_items = []
            for lead_idx, dm_idx, lead, dm in chunk:
                item: dict = {
                    "enrich_fields": ["contact.phones"],
                    "custom": {"ref": f"{lead_idx}:{dm_idx}"},
                }
                if dm.first_name:
                    item["first_name"] = dm.first_name
                if dm.last_name:
                    item["last_name"] = dm.last_name
                if lead.domain:
                    item["domain"] = lead.domain
                if lead.company_name:
                    item["company_name"] = lead.company_name
                if dm.linkedin_url:
                    item["linkedin_url"] = dm.linkedin_url
                payload_items.append(item)

            submit_resp = await http.post(
                FULLENRICH_BULK_URL,
                headers=headers,
                json={"name": "VE Lead Phone Enrichment", "data": payload_items},
            )
            if submit_resp.status_code not in (200, 201, 202):
                err = f"http_{submit_resp.status_code}"
                logger.warning(
                    "[contacts:fullenrich] bulk submit failed HTTP %d: %s",
                    submit_resp.status_code,
                    submit_resp.text[:300],
                )
                for lead_idx, _, lead, _ in chunk:
                    lead.errors["fullenrich_phone"] = err
                break

            enrichment_id = (submit_resp.json() or {}).get("enrichment_id")
            if not enrichment_id:
                logger.warning("[contacts:fullenrich] missing enrichment_id in response")
                for _, _, lead, _ in chunk:
                    lead.errors["fullenrich_phone"] = "missing_enrichment_id"
                break

            logger.info(
                "[contacts:fullenrich] submitted %d contacts (enrichment_id=%s); polling...",
                len(chunk),
                enrichment_id,
            )

            # Poll until FullEnrich finishes the async waterfall (polling itself costs 0 credits).
            elapsed = 0.0
            result_data: dict = {}
            while True:
                poll_resp = await http.get(f"{FULLENRICH_BULK_URL}/{enrichment_id}", headers=headers)
                # FullEnrich returns HTTP 402 with the full partial JSON body when credits run low.
                if poll_resp.status_code not in (200, 402):
                    logger.warning("[contacts:fullenrich] poll HTTP %d for %s", poll_resp.status_code, enrichment_id)
                    break

                result_data = poll_resp.json() or {}
                status = str(result_data.get("status") or "").upper()
                if status in FULLENRICH_TERMINAL_STATUSES:
                    logger.info("[contacts:fullenrich] enrichment %s status=%s", enrichment_id, status)
                    if status in ("CREDITS_INSUFFICIENT", "CANCELED_CREDITS_EXHAUSTED"):
                        for _, _, lead, _ in chunk:
                            lead.errors.setdefault("fullenrich_phone", "credits_insufficient")
                    break

                if elapsed >= max_wait_sec:
                    logger.warning("[contacts:fullenrich] timed out waiting for %s (last status=%s)", enrichment_id, status)
                    for _, _, lead, _ in chunk:
                        lead.errors["fullenrich_phone"] = f"timeout_{status or 'pending'}"
                    break

                await asyncio.sleep(poll_interval_sec)
                elapsed += poll_interval_sec

            rows = result_data.get("datas") or result_data.get("data") or []
            for row in rows:
                custom = row.get("custom") or {}
                ref = str(custom.get("ref") or "")
                if ":" not in ref:
                    continue
                try:
                    lead_idx_str, dm_idx_str = ref.split(":", 1)
                    lead_idx, dm_idx = int(lead_idx_str), int(dm_idx_str)
                except ValueError:
                    continue

                contact_payload = row.get("contact") or row.get("contact_info") or {}
                phone, phone_type = _extract_fullenrich_phone(contact_payload)
                if not phone:
                    continue

                dm = leads[lead_idx].decision_makers[dm_idx]
                leads[lead_idx].decision_makers[dm_idx] = dm.model_copy(
                    update={
                        "phone": phone,
                        "phone_type": phone_type or "UNKNOWN",
                        "phone_source": "fullenrich",
                    }
                )
                found_count += 1
    except Exception as exc:
        logger.warning("[contacts:fullenrich] error: %s", exc)
    finally:
        if owns_client:
            await http.aclose()

    return found_count


async def collect_contacts_for_company(
    company_name: str,
    domain: str,
    tier: str,
    total_score: int,
    max_per_company: int = 2,
    include_phone: bool = False,
    pace_seconds: float = TOMBA_PACE_SECONDS,
) -> LeadContacts:
    """
    Full decision-maker waterfall for one KEEP company:
    1. Serper + Groq LinkedIn discovery (fallback: Tomba domain-search)
    2. Email waterfall: Tomba -> Hunter -> Apollo
    3. Optional phone lookup via Tomba phone-finder (only if include_phone=True)
    """
    errors: dict[str, str] = {}
    tomba_rate_limited = False

    async with httpx.AsyncClient(timeout=20.0) as client:
        people = await discover_decision_makers_serper(
            company_name=company_name,
            domain=domain,
            max_people=max_per_company,
            client=client,
        )

        if not people:
            people, tomba_rate_limited = await tomba_domain_search(
                domain=domain,
                max_people=max_per_company,
                client=client,
            )
            if tomba_rate_limited:
                errors["tomba"] = "rate_limited_429"

        enriched: list[DecisionMakerContact] = []
        for idx, person in enumerate(people):
            # 1. Tomba primary (spaced safely for 1 req/sec limit).
            if not person.email and not tomba_rate_limited:
                if idx > 0 and pace_seconds > 0:
                    await asyncio.sleep(pace_seconds)
                person, hit_429 = await tomba_find_email(domain, person, client=client)
                if hit_429:
                    tomba_rate_limited = True
                    errors["tomba"] = "rate_limited_429"

            # 2. Hunter fallback (preserves Tomba / handles 429 or misses).
            if not person.email:
                person = await hunter_find_email(domain, person, client=client)

            # 3. Apollo optional last-resort fallback.
            if not person.email:
                person = await apollo_match_person(domain, person, client=client)

            # 4. Optional phone reveal (opt-in only; 5 credits/hit on Tomba).
            if include_phone and not person.phone and not tomba_rate_limited:
                if pace_seconds > 0:
                    await asyncio.sleep(pace_seconds)
                person, hit_429 = await tomba_find_phone(person, client=client)
                if hit_429:
                    tomba_rate_limited = True
                    errors["tomba_phone"] = "rate_limited_429"

            enriched.append(person)

    return LeadContacts(
        company_name=company_name,
        domain=domain,
        tier=tier,
        total_score=total_score,
        decision_makers=enriched,
        errors=errors,
    )
