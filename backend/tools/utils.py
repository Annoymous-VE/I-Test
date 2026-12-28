import re
from typing import Optional
from urllib.parse import urlsplit

# Subdomains that should be stripped to recover the company's root domain.
NON_BRAND_SUBDOMAINS = (
    "www.",
    "career.",
    "careers.",
    "jobs.",
    "boards.",
    "apply.",
)

COUNTRY_ISO2_MAP = {
    "united states": "US",
    "usa": "US",
    "us": "US",
    "germany": "DE",
    "australia": "AU",
    "united kingdom": "GB",
    "uk": "GB",
    "canada": "CA",
    "india": "IN",
    "france": "FR",
    "netherlands": "NL",
    "singapore": "SG",
    "ireland": "IE",
    "spain": "ES",
    "italy": "IT",
    "sweden": "SE",
    "switzerland": "CH",
    "denmark": "DK",
    "norway": "NO",
    "austria": "AT",
    "belgium": "BE",
    "new zealand": "NZ",
    "united arab emirates": "AE",
    "uae": "AE",
    "israel": "IL",
    "brazil": "BR",
    "japan": "JP",
}


def country_to_iso2(country: str) -> Optional[str]:
    """Convert a country name or 2-letter code to uppercase ISO 3166-1 alpha-2."""
    cleaned = country.strip().lower()
    if cleaned in COUNTRY_ISO2_MAP:
        return COUNTRY_ISO2_MAP[cleaned]
    if len(cleaned) == 2 and cleaned.isalpha():
        return cleaned.upper()
    return None


def is_redirect_url(url: str) -> bool:
    """Return True if a URL is a search-engine redirect (e.g., google.com/goto)."""
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        return "google." in host and parsed.path.startswith("/goto")
    except Exception:
        return False


def normalize_url(url: str) -> str:
    """Normalize an HTTP/HTTPS URL to a clean https://host/path string."""
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https"):
            return ""
        hostname = (parsed.hostname or "").lower().removeprefix("www.")
        if not hostname:
            return ""
        path = parsed.path.rstrip("/")
        return f"https://{hostname}{path}" if path else f"https://{hostname}"
    except Exception:
        return ""


def extract_domain(url: str) -> Optional[str]:
    """Extract the company root hostname, stripping common non-brand subdomains."""
    try:
        hostname = (urlsplit(url).hostname or "").lower()
        if not hostname:
            return None
        for prefix in NON_BRAND_SUBDOMAINS:
            if hostname.startswith(prefix):
                hostname = hostname.removeprefix(prefix)
                break
        return hostname or None
    except Exception:
        return None


def is_within_employee_range(
    employee_count: Optional[int],
    employee_min: int,
    employee_max: int,
) -> bool:
    """Deterministic numeric check with a hard cap at 1000 employees. Unknown counts pass to classifier."""
    from tools.eligibility_rules import cap_employee_max

    if employee_count is None:
        return True
    if employee_min > 0 and employee_count < employee_min:
        return False
    if employee_count > cap_employee_max(employee_max):
        return False
    return True


def is_matching_country(
    candidate_country: Optional[str],
    target_countries: list[str],
) -> bool:
    """Deterministic ISO-2 country check. Unknown countries (None) pass through."""
    if not candidate_country or not target_countries:
        return True
    target_codes = {code for c in target_countries if (code := country_to_iso2(c))}
    if not target_codes:
        return True
    candidate_code = country_to_iso2(candidate_country)
    if not candidate_code:
        return True
    return candidate_code in target_codes


def parse_exa_profile(markdown: str) -> dict:
    """Extract structured firmographic fields from an Exa category='company' markdown snippet."""
    profile: dict = {
        "company_name": None,
        "employee_count": None,
        "industry": None,
        "city": None,
        "country": None,
        "company_type": None,
        "founded_year": None,
        "is_public": False,
    }
    if not markdown:
        return profile

    heading = re.search(r"^#\s+(.+)$", markdown, re.MULTILINE)
    if heading:
        profile["company_name"] = heading.group(1).strip()

    emp_match = re.search(r"-\s*Employees:\s*([\d,]+)", markdown, re.IGNORECASE)
    if not emp_match:
        emp_match = re.search(r"\bemploys\s+([\d,]+)\s+people\b", markdown, re.IGNORECASE)
    if emp_match:
        try:
            profile["employee_count"] = int(emp_match.group(1).replace(",", ""))
        except ValueError:
            pass

    industry_match = re.search(r"-\s*Industry:\s*(.+)$", markdown, re.MULTILINE | re.IGNORECASE)
    if industry_match:
        profile["industry"] = industry_match.group(1).strip()

    hq_match = re.search(r"-\s*Headquarters:\s*(.+)$", markdown, re.MULTILINE | re.IGNORECASE)
    if hq_match:
        parts = [p.strip() for p in hq_match.group(1).split(",") if p.strip()]
        if len(parts) >= 2:
            profile["city"] = parts[0]
            profile["country"] = parts[-1]
        elif len(parts) == 1:
            profile["country"] = parts[0]
    else:
        # Fallback for prose like "Headquartered in Raleigh, North Carolina, United States."
        prose_hq = re.search(
            r"\bHeadquartered in\s+([^.\n]+?)(?:\s+with\b|[.\n])",
            markdown,
            re.IGNORECASE,
        )
        if prose_hq:
            parts = [p.strip() for p in prose_hq.group(1).split(",") if p.strip()]
            if len(parts) >= 2:
                profile["city"] = parts[0]
                profile["country"] = parts[-1]
            elif len(parts) == 1:
                profile["country"] = parts[0]

    type_match = re.search(r"-\s*Type:\s*(.+)$", markdown, re.MULTILINE | re.IGNORECASE)
    profile["company_type"] = type_match.group(1).strip() if type_match else None
    profile["is_public"] = bool(
        re.search(r"(-\s*Type:\s*Public company|-\s*Stock Symbols:\s*)", markdown, re.IGNORECASE)
    )

    founded_match = re.search(r"-\s*Founded:\s*(\d{4})\b", markdown, re.IGNORECASE)
    if not founded_match:
        founded_match = re.search(r"\bfounded(?:\s+in)?\s+(\d{4})\b", markdown, re.IGNORECASE)
    if founded_match:
        year = int(founded_match.group(1))
        if 1900 <= year <= 2030:
            profile["founded_year"] = year

    return profile
