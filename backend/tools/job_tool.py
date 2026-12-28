import asyncio
import logging
import os
import re
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urlsplit

import httpx
from dotenv import load_dotenv

from schemas.enrichment import EmploymentType, JobPosting, WorkMode
from tools.enrichment_storage import normalize_job_title

load_dotenv()

logger = logging.getLogger(__name__)

THEIRSTACK_JOBS_URL = "https://api.theirstack.com/v1/jobs/search"
SERPER_URL = "https://google.serper.dev/search"
TAVILY_EXTRACT_URL = "https://api.tavily.com/extract"

MAX_DESCRIPTION_CHARS = 3000


def parse_employment_type(raw_values: list[str] | str | None) -> EmploymentType:
    """Map provider employment status strings to the minimal EmploymentType enum."""
    if not raw_values:
        return "unknown"
    text = " ".join(raw_values).lower() if isinstance(raw_values, list) else str(raw_values).lower()
    if "intern" in text:
        return "internship"
    if "part" in text:
        return "part_time"
    if "contract" in text or "freelance" in text or "temp" in text:
        return "contract"
    if "full" in text:
        return "full_time"
    return "unknown"


def parse_work_mode(
    remote_flag: Optional[bool] = None,
    hybrid_flag: Optional[bool] = None,
    text: str = "",
) -> WorkMode:
    """Determine remote/hybrid/onsite from structured flags first, then text cues."""
    if remote_flag is True:
        return "remote"
    if hybrid_flag is True:
        return "hybrid"
    lowered = (text or "").lower()
    if re.search(r"\b(remote|work from home|wfh|anywhere)\b", lowered):
        if "hybrid" in lowered:
            return "hybrid"
        return "remote"
    if "hybrid" in lowered:
        return "hybrid"
    if re.search(r"\b(on-site|onsite|in-office|in office)\b", lowered):
        return "onsite"
    return "unknown"


def is_within_days(date_str: str, days: int = 7, ref_date: Optional[datetime] = None) -> bool:
    """Return True if an ISO YYYY-MM-DD date string is within `days` of ref_date."""
    if not date_str:
        return False
    try:
        parsed = datetime.strptime(date_str[:10], "%Y-%m-%d")
        anchor = ref_date or datetime.now()
        return (anchor - parsed) <= timedelta(days=days)
    except ValueError:
        return False


def _trim_description(text: str, limit: int = MAX_DESCRIPTION_CHARS) -> str:
    cleaned = " ".join((text or "").split())
    return cleaned[:limit]


async def fetch_theirstack_jobs(
    domain: str,
    lookback_days: int = 60,
    limit: int = 20,
    api_key: Optional[str] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> list[JobPosting]:
    """Fetch company job postings over the last `lookback_days` from TheirStack."""
    key = api_key or os.getenv("THEIRSTACK_API_KEY")
    if not key or not domain:
        return []

    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    payload = {
        "company_domain_or": [domain],
        "posted_at_max_age_days": lookback_days,
        "limit": limit,
    }

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=25.0)
    try:
        data: dict = {}
        for attempt in range(3):
            resp = await http.post(THEIRSTACK_JOBS_URL, headers=headers, json=payload)
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                reset_hdr = resp.headers.get("RateLimit-Reset") or resp.headers.get("Retry-After")
                delay = int(reset_hdr) if reset_hdr and reset_hdr.isdigit() else min(2 ** (attempt + 1), 8)
                logger.warning("[job:theirstack] %s HTTP %d, waiting %ds", domain, resp.status_code, delay)
                await asyncio.sleep(delay)
                continue
            resp.raise_for_status()
            data = resp.json()
            break
    finally:
        if owns_client:
            await http.aclose()

    jobs: list[JobPosting] = []
    for item in data.get("data", []):
        title = (item.get("job_title") or item.get("title") or "").strip()
        if not title:
            continue
        desc = _trim_description(item.get("description") or "")
        date_posted = str(item.get("date_posted") or "")[:10]
        reposted = bool(item.get("reposted"))
        emp_type = parse_employment_type(item.get("employment_statuses"))
        location = (item.get("short_location") or item.get("location") or "").strip() or None
        work_mode = parse_work_mode(item.get("remote"), item.get("hybrid"), f"{title} {location or ''} {desc[:400]}")
        url = item.get("final_url") or item.get("url") or item.get("source_url")

        jobs.append(
            JobPosting(
                title=title,
                description=desc,
                date_posted=date_posted,
                employment_type=emp_type,
                location=location,
                work_mode=work_mode,
                repost=reposted,
                repost_evidence="theirstack_reposted_flag" if reposted else None,
                within_7d=is_within_days(date_posted, days=7),
                source="theirstack",
                url=url,
            )
        )

    return jobs


def _extract_career_urls_from_text(description: str, domain: str) -> list[str]:
    """Find career or public ATS URLs already mentioned in company_description."""
    if not description:
        return []
    urls = re.findall(r"https?://[^\s\)\]>\"']+", description)
    matches: list[str] = []
    for url in urls:
        lowered = url.lower()
        if any(
            token in lowered
            for token in (
                "career",
                "jobs",
                "greenhouse.io",
                "lever.co",
                "ashbyhq.com",
                "workable.com",
            )
        ):
            if domain.lower() in lowered or any(
                ats in lowered for ats in ("greenhouse.io", "lever.co", "ashbyhq.com", "workable.com")
            ):
                matches.append(url.rstrip(".,;"))
    return list(dict.fromkeys(matches))


async def _fetch_public_ats_jobs(ats_url: str, client: httpx.AsyncClient) -> list[JobPosting]:
    """Fetch structured jobs directly from Greenhouse or Lever public JSON endpoints."""
    parsed = urlsplit(ats_url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return []
    slug = parts[0]

    jobs: list[JobPosting] = []
    try:
        if host == "boards.greenhouse.io":
            api_url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
            resp = await client.get(api_url, timeout=15.0)
            if resp.status_code != 200:
                return []
            for item in resp.json().get("jobs", [])[:25]:
                title = (item.get("title") or "").strip()
                if not title:
                    continue
                loc = (item.get("location") or {}).get("name")
                updated = str(item.get("updated_at") or "")[:10]
                raw_desc = re.sub(r"<[^>]+>", " ", item.get("content") or "")
                desc = _trim_description(raw_desc)
                jobs.append(
                    JobPosting(
                        title=title,
                        description=desc,
                        date_posted=updated,
                        employment_type=parse_employment_type(desc[:300]),
                        location=loc,
                        work_mode=parse_work_mode(text=f"{title} {loc or ''} {desc[:400]}"),
                        within_7d=is_within_days(updated, days=7),
                        source="career_page",
                        url=item.get("absolute_url") or ats_url,
                    )
                )
        elif host == "jobs.lever.co":
            api_url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
            resp = await client.get(api_url, timeout=15.0)
            if resp.status_code != 200:
                return []
            for item in resp.json()[:25]:
                title = (item.get("text") or "").strip()
                if not title:
                    continue
                cats = item.get("categories") or {}
                loc = cats.get("location")
                commitment = cats.get("commitment")
                created_ms = item.get("createdAt")
                date_str = (
                    datetime.fromtimestamp(created_ms / 1000).strftime("%Y-%m-%d")
                    if isinstance(created_ms, (int, float))
                    else ""
                )
                desc = _trim_description(item.get("descriptionPlain") or "")
                jobs.append(
                    JobPosting(
                        title=title,
                        description=desc,
                        date_posted=date_str,
                        employment_type=parse_employment_type(commitment),
                        location=loc,
                        work_mode=parse_work_mode(text=f"{title} {loc or ''} {item.get('workplaceType', '')}"),
                        within_7d=is_within_days(date_str, days=7),
                        source="career_page",
                        url=item.get("hostedUrl") or ats_url,
                    )
                )
    except Exception as exc:
        logger.debug("[job:ats] Failed fetching %s: %s", ats_url, exc)
    return jobs


async def fetch_career_page_jobs(
    company_name: str,
    domain: str,
    company_description: Optional[str] = None,
    serper_key: Optional[str] = None,
    tavily_key: Optional[str] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> list[JobPosting]:
    """Discover company career/ATS page and extract postings via ATS API or Tavily Extract."""
    s_key = serper_key or os.getenv("SERPER_API_KEY")
    t_key = tavily_key or os.getenv("TAVILY_API_KEY")

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=20.0)
    try:
        candidate_urls = _extract_career_urls_from_text(company_description or "", domain)

        if not candidate_urls and s_key and domain:
            try:
                resp = await http.post(
                    SERPER_URL,
                    headers={"X-API-KEY": s_key, "Content-Type": "application/json"},
                    json={"q": f'site:{domain} (careers OR jobs OR "open positions")', "num": 5},
                )
                if resp.status_code == 200:
                    for item in resp.json().get("organic", []):
                        link = (item.get("link") or "").strip()
                        if link:
                            candidate_urls.append(link)
            except Exception as exc:
                logger.debug("[job:career_serper] %s error: %s", domain, exc)

        if not candidate_urls:
            return []

        # 1. Try structured ATS JSON APIs first if any ATS URL was discovered.
        for url in candidate_urls:
            if any(h in url.lower() for h in ("boards.greenhouse.io", "jobs.lever.co")):
                ats_jobs = await _fetch_public_ats_jobs(url, http)
                if ats_jobs:
                    return ats_jobs

        # 2. Fallback: extract career page text via Tavily Extract and parse job lines.
        if not t_key:
            return []

        target_url = candidate_urls[0]
        try:
            tv_resp = await http.post(
                TAVILY_EXTRACT_URL,
                headers={"Authorization": f"Bearer {t_key}", "Content-Type": "application/json"},
                json={"urls": [target_url], "extract_depth": "basic"},
            )
            if tv_resp.status_code != 200:
                return []
            results = tv_resp.json().get("results", [])
            if not results:
                return []
            raw_content = results[0].get("raw_content") or ""
            return _parse_career_markdown_jobs(raw_content, target_url, company_name)
        except Exception as exc:
            logger.debug("[job:tavily] %s error: %s", domain, exc)
            return []
    finally:
        if owns_client:
            await http.aclose()


def _parse_career_markdown_jobs(markdown: str, page_url: str, company_name: str) -> list[JobPosting]:
    """Conservative heuristic parser for role titles on extracted career pages."""
    if not markdown:
        return []
    role_hints = re.compile(
        r"\b(engineer|developer|designer|manager|specialist|analyst|coordinator|assistant|"
        r"accountant|bookkeeper|paralegal|marketer|support|operations|representative|scientist|recruiter)\b",
        re.IGNORECASE,
    )
    skip_words = ("cookie", "privacy", "terms", "benefit", "perks", "our culture", "about us", "apply now")
    jobs: list[JobPosting] = []
    seen: set[str] = set()

    for line in markdown.splitlines():
        cleaned = re.sub(r"^[#*\-\s\[\]]+", "", line).split("](")[0].strip()
        if not (4 <= len(cleaned) <= 90):
            continue
        lowered = cleaned.lower()
        if any(s in lowered for s in skip_words) or company_name.lower() == lowered:
            continue
        if not role_hints.search(cleaned):
            continue
        norm = normalize_job_title(cleaned)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        jobs.append(
            JobPosting(
                title=cleaned,
                description=cleaned,
                date_posted="",
                employment_type=parse_employment_type(cleaned),
                work_mode=parse_work_mode(text=cleaned),
                source="career_page",
                url=page_url,
            )
        )
        if len(jobs) >= 15:
            break
    return jobs


async def fetch_linkedin_serper_jobs(
    company_name: str,
    domain: str,
    serper_key: Optional[str] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> list[JobPosting]:
    """Find company LinkedIn job listings & 'Reposted' signals safely via Serper Google Index."""
    s_key = serper_key or os.getenv("SERPER_API_KEY")
    if not s_key or not company_name:
        return []

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=20.0)
    try:
        resp = await http.post(
            SERPER_URL,
            headers={"X-API-KEY": s_key, "Content-Type": "application/json"},
            json={"q": f'site:linkedin.com/jobs/view "{company_name}"', "num": 10},
        )
        if resp.status_code != 200:
            return []
        items = resp.json().get("organic", [])
    except Exception as exc:
        logger.debug("[job:linkedin_serper] %s error: %s", domain, exc)
        return []
    finally:
        if owns_client:
            await http.aclose()

    jobs: list[JobPosting] = []
    for item in items:
        raw_title = (item.get("title") or "").strip()
        snippet = (item.get("snippet") or "").strip()
        link = (item.get("link") or "").strip()
        if not raw_title or "linkedin.com/jobs" not in link.lower():
            continue

        # Strip common LinkedIn suffixes like "Company hiring Role in Location | LinkedIn"
        cleaned_title = raw_title.split("|")[0].strip()
        hiring_match = re.search(r"\bhiring\s+(.+?)(?:\s+in\s+.+)?$", cleaned_title, re.IGNORECASE)
        if hiring_match:
            cleaned_title = hiring_match.group(1).strip()

        repost_match = re.search(r"(reposted\s+\d+\s+(?:day|week|month)s?\s+ago|reposted)", snippet, re.IGNORECASE)
        reposted = bool(repost_match)
        evidence = f"linkedin_snippet: {repost_match.group(1)}" if repost_match else None

        jobs.append(
            JobPosting(
                title=cleaned_title[:120],
                description=_trim_description(snippet),
                date_posted=(item.get("date") or "")[:10],
                employment_type=parse_employment_type(f"{cleaned_title} {snippet}"),
                work_mode=parse_work_mode(text=f"{cleaned_title} {snippet}"),
                repost=reposted,
                repost_evidence=evidence,
                within_7d=is_within_days(str(item.get("date") or ""), days=7),
                source="linkedin",
                url=link,
            )
        )
    return jobs


def deduplicate_and_mark_reposts(
    jobs: list[JobPosting],
    domain_history: dict[str, dict] | None = None,
    today: Optional[str] = None,
) -> list[JobPosting]:
    """
    Deduplicate jobs across TheirStack / Career Page / LinkedIn by normalized title
    and enrich `repost` + `repost_evidence` using cross-source & job_history.json matches.
    """
    today_dt = datetime.strptime(today[:10], "%Y-%m-%d") if today else datetime.now()
    history = domain_history or {}
    merged: dict[str, JobPosting] = {}
    sources_seen: dict[str, set[str]] = {}

    for job in jobs:
        norm = normalize_job_title(job.title)
        if not norm:
            continue

        sources_seen.setdefault(norm, set()).add(job.source)
        existing = merged.get(norm)
        if existing is None:
            merged[norm] = job
            continue

        # Keep richer description, earliest/valid date, and union repost signals.
        best_desc = existing.description if len(existing.description) >= len(job.description) else job.description
        best_date = existing.date_posted or job.date_posted
        best_mode = existing.work_mode if existing.work_mode != "unknown" else job.work_mode
        best_type = existing.employment_type if existing.employment_type != "unknown" else job.employment_type
        best_loc = existing.location or job.location
        is_repost = existing.repost or job.repost
        evidence = existing.repost_evidence or job.repost_evidence

        merged[norm] = existing.model_copy(
            update={
                "description": best_desc,
                "date_posted": best_date,
                "work_mode": best_mode,
                "employment_type": best_type,
                "location": best_loc,
                "repost": is_repost,
                "repost_evidence": evidence,
                "within_7d": existing.within_7d or job.within_7d,
            }
        )

    # Check persisted job_history.json for month-over-month repost confirmation.
    final_list: list[JobPosting] = []
    for norm, job in merged.items():
        hist_entry = history.get(norm)
        if hist_entry and hist_entry.get("first_seen"):
            try:
                first_dt = datetime.strptime(hist_entry["first_seen"][:10], "%Y-%m-%d")
                if (today_dt - first_dt).days >= 25 or (
                    (first_dt.year, first_dt.month) < (today_dt.year, today_dt.month)
                ):
                    job = job.model_copy(
                        update={
                            "repost": True,
                            "repost_evidence": job.repost_evidence
                            or f"history_match_since_{hist_entry['first_seen']}",
                        }
                    )
            except ValueError:
                pass
        elif not job.repost and len(sources_seen.get(norm, set())) > 1 and not job.repost_evidence:
            # Cross-source appearance without explicit repost flag -> suspected repost note only.
            job = job.model_copy(update={"repost_evidence": "suspected_cross_source_match"})

        final_list.append(job)

    return final_list


async def collect_company_jobs(
    company_name: str,
    domain: str,
    company_description: Optional[str] = None,
    domain_history: dict[str, dict] | None = None,
    theirstack_semaphore: Optional[asyncio.Semaphore] = None,
) -> list[JobPosting]:
    """Run TheirStack + Career Page + LinkedIn Serper concurrently and return deduplicated jobs."""
    async def _run_ts() -> list[JobPosting]:
        if theirstack_semaphore is not None:
            async with theirstack_semaphore:
                return await fetch_theirstack_jobs(domain=domain, lookback_days=60, limit=20)
        return await fetch_theirstack_jobs(domain=domain, lookback_days=60, limit=20)

    results = await asyncio.gather(
        _run_ts(),
        fetch_career_page_jobs(company_name=company_name, domain=domain, company_description=company_description),
        fetch_linkedin_serper_jobs(company_name=company_name, domain=domain),
        return_exceptions=True,
    )

    combined: list[JobPosting] = []
    for res in results:
        if isinstance(res, list):
            combined.extend(res)
        elif isinstance(res, Exception):
            logger.warning("[job] Sub-source failed for %s: %s", domain, res)

    return deduplicate_and_mark_reposts(combined, domain_history=domain_history)
