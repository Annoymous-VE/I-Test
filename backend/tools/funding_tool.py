import json
import logging
import os
import re
from typing import Optional

import httpx
from dotenv import load_dotenv

from schemas.enrichment import FundingInfo, FundingRound, FundingStatus

load_dotenv()

logger = logging.getLogger(__name__)

APOLLO_ENRICH_URL = "https://api.apollo.io/api/v1/organizations/enrich"
FUNDABLE_DEALS_URL = "https://www.tryfundable.ai/api/v1/company/deals"
SERPER_URL = "https://google.serper.dev/search"
GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"


def parse_amount_usd(raw: object) -> Optional[float]:
    """Parse numeric or human-readable amounts like '125M', '$1.5B', '500K' into USD float."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw) if raw > 0 else None

    text = str(raw).strip().upper().replace(",", "").replace("$", "")
    match = re.match(r"^(\d+(?:\.\d+)?)\s*([KMB])?$", text)
    if not match:
        return None
    num = float(match.group(1))
    suffix = match.group(2)
    mult = {"K": 1e3, "M": 1e6, "B": 1e9}.get(suffix or "", 1.0)
    return num * mult


def format_usd_display(amount: Optional[float]) -> Optional[str]:
    """Format a USD float into a compact display string like '$12.5M'."""
    if amount is None or amount <= 0:
        return None
    if amount >= 1e9:
        return f"${amount / 1e9:.1f}B"
    if amount >= 1e6:
        return f"${amount / 1e6:.1f}M"
    if amount >= 1e3:
        return f"${amount / 1e3:.0f}K"
    return f"${amount:.0f}"


async def fetch_apollo_funding(
    domain: str,
    api_key: Optional[str] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> tuple[Optional[FundingInfo], dict]:
    """
    Fetch organization funding & firmographic signals from Apollo /organizations/enrich.
    Returns (FundingInfo | None, extra_signals_dict).
    """
    key = api_key or os.getenv("APOLLO_ENRICH_API_KEY")
    if not key or not domain:
        return None, {}

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=20.0)
    try:
        resp = await http.get(
            APOLLO_ENRICH_URL,
            headers={"X-Api-Key": key, "Content-Type": "application/json"},
            params={"domain": domain},
        )
        if resp.status_code != 200:
            logger.debug("[funding:apollo] %s HTTP %d", domain, resp.status_code)
            return None, {}
        org = resp.json().get("organization") or {}
    except Exception as exc:
        logger.debug("[funding:apollo] %s error: %s", domain, exc)
        return None, {}
    finally:
        if owns_client:
            await http.aclose()

    if not org:
        return None, {}

    extra_signals = {
        "linkedin_url": org.get("linkedin_url"),
        "employee_count": org.get("estimated_num_employees"),
    }

    total_usd = parse_amount_usd(org.get("total_funding"))
    total_disp = org.get("total_funding_printed") or format_usd_display(total_usd)
    latest_stage = org.get("latest_funding_stage")
    latest_date = str(org.get("latest_funding_round_date") or "")[:10] or None

    rounds: list[FundingRound] = []
    source_urls: list[str] = []
    for ev in org.get("funding_events") or []:
        ev_amt = parse_amount_usd(ev.get("amount"))
        ev_disp = f"{ev.get('currency', '$')}{ev.get('amount')}" if ev.get("amount") else format_usd_display(ev_amt)
        inv_raw = ev.get("investors") or ""
        investors = [i.strip() for i in str(inv_raw).split(",") if i.strip()]
        news_url = (ev.get("news_url") or "").strip()
        if news_url:
            source_urls.append(news_url)
        rounds.append(
            FundingRound(
                round_type=(ev.get("type") or "Unknown").strip(),
                amount_usd=ev_amt,
                amount_display=ev_disp,
                announced_date=str(ev.get("date") or "")[:10] or None,
                investors=investors[:5],
            )
        )

    status: FundingStatus = "unverified"
    if total_usd or rounds:
        status = "verified" if (total_usd and (rounds or latest_date)) else "partial"

    if status == "unverified" and not latest_stage:
        return None, extra_signals

    info = FundingInfo(
        total_raised_usd=total_usd,
        total_raised_display=total_disp,
        latest_round_type=latest_stage,
        latest_round_date=latest_date,
        rounds=rounds,
        funding_status=status,
        source="apollo",
        source_urls=list(dict.fromkeys(source_urls))[:5],
    )
    return info, extra_signals


async def fetch_fundable_funding(
    domain: str,
    api_key: Optional[str] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> Optional[FundingInfo]:
    """Secondary structured funding lookup via Fundable (www.tryfundable.ai)."""
    key = api_key or os.getenv("FUNDABLE_API_KEY")
    if not key or not domain:
        return None

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=20.0)
    try:
        resp = await http.get(
            FUNDABLE_DEALS_URL,
            headers={"Authorization": f"Bearer {key}"},
            params={"domain": domain},
        )
        if resp.status_code != 200:
            logger.debug("[funding:fundable] %s HTTP %d", domain, resp.status_code)
            return None
        deals = resp.json().get("data") or []
    except Exception as exc:
        logger.debug("[funding:fundable] %s error: %s", domain, exc)
        return None
    finally:
        if owns_client:
            await http.aclose()

    if not deals:
        return None

    rounds: list[FundingRound] = []
    total_usd = 0.0
    source_urls: list[str] = []
    for d in deals:
        amt = parse_amount_usd(d.get("amount"))
        if amt:
            total_usd += amt
        invs = [inv.get("name") for inv in (d.get("investors") or []) if inv.get("name")]
        for src in d.get("sources") or []:
            if src.get("url"):
                source_urls.append(src["url"])
        rounds.append(
            FundingRound(
                round_type=d.get("round_type") or "Unknown",
                amount_usd=amt,
                amount_display=format_usd_display(amt),
                announced_date=str(d.get("announced_date") or "")[:10] or None,
                investors=invs[:5],
            )
        )

    latest = rounds[0] if rounds else None
    return FundingInfo(
        total_raised_usd=total_usd or None,
        total_raised_display=format_usd_display(total_usd or None),
        latest_round_type=latest.round_type if latest else None,
        latest_round_date=latest.announced_date if latest else None,
        rounds=rounds,
        funding_status="verified" if rounds else "unverified",
        source="fundable",
        source_urls=list(dict.fromkeys(source_urls))[:5],
    )


async def fetch_serper_groq_funding(
    company_name: str,
    domain: str,
    serper_key: Optional[str] = None,
    groq_key: Optional[str] = None,
    model: Optional[str] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> FundingInfo:
    """Fallback: search funding news via Serper and extract structured rounds via Groq."""
    s_key = serper_key or os.getenv("SERPER_API_KEY")
    g_key = groq_key or os.getenv("GROQ_API_KEY")
    groq_model = model or os.getenv("PRIMARY_LLM_MODEL", "llama-3.3-70b-versatile")
    if not s_key or not g_key:
        return FundingInfo(funding_status="unverified")

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=25.0)
    try:
        serp_resp = await http.post(
            SERPER_URL,
            headers={"X-API-KEY": s_key, "Content-Type": "application/json"},
            json={"q": f'"{company_name}" "{domain}" funding round raised Series seed', "num": 6},
        )
        if serp_resp.status_code != 200:
            return FundingInfo(funding_status="unverified")
        organic = serp_resp.json().get("organic", [])
        if not organic:
            return FundingInfo(funding_status="none")

        snippets = [
            {"title": item.get("title"), "snippet": item.get("snippet"), "url": item.get("link")}
            for item in organic
        ]
        prompt = (
            f"Extract verified venture funding details for company '{company_name}' ({domain}) "
            "from ONLY the search snippets below. Do NOT guess or invent numbers.\n"
            f"Snippets:\n{json.dumps(snippets, ensure_ascii=False)}\n\n"
            'Return strict JSON: {"total_raised_usd": number|null, "latest_round_type": string|null, '
            '"latest_round_date": "YYYY-MM-DD"|null, '
            '"funding_status": "verified"|"partial"|"bootstrapped"|"unverified"|"none", '
            '"rounds": [{"round_type": string, "amount_usd": number|null, "announced_date": "YYYY-MM-DD"|null, "investors": [string]}]}'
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
        if g_resp.status_code != 200:
            return FundingInfo(funding_status="unverified")
        parsed = json.loads(g_resp.json()["choices"][0]["message"]["content"])
        total_usd = parse_amount_usd(parsed.get("total_raised_usd"))
        rounds = [
            FundingRound(
                round_type=str(r.get("round_type") or "Unknown"),
                amount_usd=parse_amount_usd(r.get("amount_usd")),
                amount_display=format_usd_display(parse_amount_usd(r.get("amount_usd"))),
                announced_date=str(r.get("announced_date") or "")[:10] or None,
                investors=[str(i) for i in (r.get("investors") or [])[:5]],
            )
            for r in (parsed.get("rounds") or [])
        ]
        status = parsed.get("funding_status") or "unverified"
        if status not in ("verified", "partial", "bootstrapped", "unverified", "none"):
            status = "unverified"
        return FundingInfo(
            total_raised_usd=total_usd,
            total_raised_display=format_usd_display(total_usd),
            latest_round_type=parsed.get("latest_round_type"),
            latest_round_date=str(parsed.get("latest_round_date") or "")[:10] or None,
            rounds=rounds,
            funding_status=status,
            source="serper_groq",
            source_urls=[item.get("link") for item in organic[:3] if item.get("link")],
        )
    except Exception as exc:
        logger.debug("[funding:fallback] %s error: %s", domain, exc)
        return FundingInfo(funding_status="unverified")
    finally:
        if owns_client:
            await http.aclose()


async def collect_company_funding(
    company_name: str,
    domain: str,
) -> tuple[FundingInfo, dict]:
    """
    Waterfall funding collector:
    1. Apollo /organizations/enrich (also returns linkedin_url & employee_count)
    2. Fundable /company/deals (if Apollo has no verified funding)
    3. Serper + Groq extraction fallback
    """
    apollo_info, extra_signals = await fetch_apollo_funding(domain)
    if apollo_info and apollo_info.funding_status == "verified":
        return apollo_info, extra_signals

    fundable_info = await fetch_fundable_funding(domain)
    if fundable_info and fundable_info.funding_status in ("verified", "partial"):
        return fundable_info, extra_signals

    if apollo_info and apollo_info.funding_status == "partial":
        return apollo_info, extra_signals

    fallback_info = await fetch_serper_groq_funding(company_name=company_name, domain=domain)
    return fallback_info, extra_signals
