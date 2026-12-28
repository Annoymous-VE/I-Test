"""Centralized default eligibility rules applied to every search automatically."""

import asyncio
import re
from datetime import datetime
from typing import Optional
from urllib.parse import urlsplit

import httpx

# Hard cap enforced across queries, API filters, and post-search checks.
HARD_MAX_EMPLOYEES = 1000

# Prime company age window (years old). Unknown founded_year still passes through.
MIN_COMPANY_AGE_YEARS = 3
MAX_COMPANY_AGE_YEARS = 12

# Compact exclusion clause safe for Google/Serper query length and recall.
SERPER_EXCLUSION_CLAUSE = (
    "-staffing -recruiting -outsourcing -consulting -agency "
    "-freelance -marketplace"
)

# Positive natural-language qualifier safe for Exa semantic search (no -exclusions).
EXA_QUALIFIER_CLAUSE = (
    "preferably 3 to 12 years old, excluding staffing, recruiting, HR, outsourcing, "
    "consulting, services, solutions, agencies, freelancer marketplaces, job boards, and personal sites"
)

# ATS hosts are job portals, not a company's own verified website.
ATS_HOSTS = (
    "boards.greenhouse.io",
    "jobs.lever.co",
    "jobs.ashbyhq.com",
    "apply.workable.com",
)

# Known job boards and freelancer marketplaces (matched by domain).
EXCLUDED_DOMAINS = (
    "linkedin.com",
    "indeed.com",
    "glassdoor.com",
    "ziprecruiter.com",
    "monster.com",
    "dice.com",
    "wellfound.com",
    "angel.co",
    "simplyhired.com",
    "careerbuilder.com",
    "upwork.com",
    "fiverr.com",
    "toptal.com",
    "freelancer.com",
    "guru.com",
    "peopleperhour.com",
    "99designs.com",
    "flexjobs.com",
    "weworkremotely.com",
    "remoteok.com",
    "remotive.com",
    "builtin.com",
    "github.io",
    "substack.com",
    "medium.com",
    "wordpress.com",
    "blogspot.com",
)

# Regex patterns for clearly disallowed company types (word-boundary safe).
EXCLUDED_COMPANY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "consulting_or_staffing",
        re.compile(
            r"\b("
            r"staffing(?:\s+agency|\s+firm|\s+company|\s+services)?|"
            r"recruiting(?:\s+agency|\s+firm|\s+company)?|"
            r"recruitment(?:\s+agency|\s+firm|\s+company)?|"
            r"headhunting|executive\s+search|talent\s+acquisition\s+firm|"
            r"hr\s+(?:agency|firm|company|consultancy|consulting|outsourcing|solutions|services)|"
            r"human\s+resources?\s+(?:agency|firm|company|outsourcing|consulting)|"
            r"outsourcing|offshoring|staff\s+augmentation|body\s+shop|"
            r"consulting\s+(?:firm|company|agency|group|services)|"
            r"consultancy|advisory\s+firm|"
            r"(?:marketing|digital|creative|design|dev|development|software|web|it|pr|seo|recruitment|staffing|hr)\s+agency|"
            r"it\s+services|managed\s+services\s+provider|"
            r"business\s+solutions|technology\s+solutions|it\s+solutions|software\s+solutions\s+provider"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        "freelancer_marketplace",
        re.compile(
            r"\b("
            r"freelance(?:r)?\s+marketplace|freelance(?:r)?\s+platform|"
            r"connects?\s+freelancers|hire\s+freelancers|"
            r"gig\s+marketplace|talent\s+marketplace"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        "job_board",
        re.compile(
            r"\b(job\s+board|job\s+portal|job\s+aggregator|jobs\s+marketplace)\b",
            re.IGNORECASE,
        ),
    ),
]


def cap_employee_max(employee_max: int) -> int:
    """Clamp any requested employee_max to HARD_MAX_EMPLOYEES (1000)."""
    if employee_max <= 0:
        return HARD_MAX_EMPLOYEES
    return min(employee_max, HARD_MAX_EMPLOYEES)


def is_within_founded_age_range(
    founded_year: Optional[int],
    min_age: int = MIN_COMPANY_AGE_YEARS,
    max_age: int = MAX_COMPANY_AGE_YEARS,
    current_year: Optional[int] = None,
) -> bool:
    """Keep companies 3-12 years old when founded_year is known; allow None."""
    if founded_year is None:
        return True
    ref_year = current_year or datetime.now().year
    age = ref_year - founded_year
    return min_age <= age <= max_age


def is_ats_only_url(url: Optional[str]) -> bool:
    """Return True if the URL points to a public ATS host rather than a company website."""
    if not url:
        return False
    try:
        host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
        return host in ATS_HOSTS
    except Exception:
        return False


def is_excluded_domain(domain_or_url: Optional[str]) -> bool:
    """Return True for known job boards, freelancer marketplaces, or personal blog hosts."""
    if not domain_or_url:
        return False
    value = domain_or_url.strip().lower()
    if "://" in value:
        value = (urlsplit(value).hostname or "").lower()
    value = value.removeprefix("www.")
    # Ignore ATS host/slug keys handled by website verification.
    if "/" in value:
        return False
    return any(value == blocked or value.endswith(f".{blocked}") for blocked in EXCLUDED_DOMAINS)


def check_excluded_company_type(
    company_name: str,
    industry: Optional[str] = None,
    description: Optional[str] = None,
    domain: Optional[str] = None,
) -> Optional[str]:
    """Return a rejection reason string if the candidate clearly breaks Rule 1, else None."""
    if is_excluded_domain(domain):
        return "job_board"

    combined = " ".join(part for part in (company_name, industry, description) if part)
    if not combined:
        return None

    for reason, pattern in EXCLUDED_COMPANY_PATTERNS:
        if pattern.search(combined):
            return reason
    return None


def has_candidate_company_website(website: Optional[str]) -> bool:
    """Return True if the candidate has a valid HTTP/HTTPS non-ATS company website URL."""
    if not website:
        return False
    try:
        parsed = urlsplit(website.strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        if "." not in parsed.hostname:
            return False
        if is_ats_only_url(website):
            return False
        return True
    except Exception:
        return False


async def verify_website_reachable(
    url: str,
    client: httpx.AsyncClient,
    timeout: float = 5.0,
) -> bool:
    """Check that a company website responds (HEAD with GET fallback for servers blocking HEAD)."""
    if not has_candidate_company_website(url):
        return False
    try:
        resp = await client.head(url, follow_redirects=True, timeout=timeout)
        if resp.status_code < 400:
            return True
        if resp.status_code in (403, 405):
            # Many real sites block HEAD requests or bot user-agents on HEAD.
            get_resp = await client.get(url, follow_redirects=True, timeout=timeout)
            return get_resp.status_code < 400
        return False
    except Exception:
        return False


async def filter_verified_websites(
    urls: list[str],
    concurrency: int = 8,
    timeout: float = 5.0,
) -> dict[str, bool]:
    """Concurrently verify a batch of candidate websites and return {url: is_reachable}."""
    unique_urls = list(dict.fromkeys(urls))
    if not unique_urls:
        return {}

    semaphore = asyncio.Semaphore(concurrency)
    headers = {"User-Agent": "Mozilla/5.0 (compatible; LeadVerifier/1.0)"}

    async with httpx.AsyncClient(headers=headers) as client:
        async def _check(url: str) -> tuple[str, bool]:
            async with semaphore:
                return url, await verify_website_reachable(url, client, timeout=timeout)

        pairs = await asyncio.gather(*(_check(u) for u in unique_urls))

    return dict(pairs)
