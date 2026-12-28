import json
import logging
import os
from typing import Optional

import httpx
from dotenv import load_dotenv

from industries import THEIRSTACK_EXCLUDED_INDUSTRY_IDS, get_industry_config
from schemas.search_queries import MarketSlice, SourceQuery, SourceQueryBatch
from tools.eligibility_rules import (
    ATS_HOSTS,
    EXA_QUALIFIER_CLAUSE,
    SERPER_EXCLUSION_CLAUSE,
    cap_employee_max,
)
from tools.utils import country_to_iso2

load_dotenv()

logger = logging.getLogger(__name__)

GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"

# Fixed number of tailored queries generated for every search source.
QUERIES_PER_SOURCE = 3

# Simple fallback sub-niches per category in case Groq is unavailable.
FALLBACK_SUB_NICHES: dict[str, list[str]] = {
    "tech_engineering": [
        "B2B SaaS software company",
        "industrial automation software company",
        "developer tools software company",
        "embedded electronics product company",
        "logistics technology platform",
        "cybersecurity product company",
    ],
    "marketing_creative": [
        "performance marketing company",
        "B2B brand design studio",
        "ecommerce growth company",
        "digital product design company",
        "content marketing company",
        "paid media company",
    ],
    "financial_services": [
        "B2B fintech software company",
        "accounting software company",
        "corporate tax platform",
        "automated payroll platform",
        "accounts payable software company",
        "expense management platform",
    ],
    "legal_services": [
        "boutique corporate law firm",
        "intellectual property law firm",
        "immigration law firm",
        "employment law practice",
        "real estate law firm",
        "commercial litigation firm",
    ],
    "medical_healthcare": [
        "medical billing software company",
        "dental practice management group",
        "multi-clinic physical therapy provider",
        "outpatient healthcare clinic group",
        "healthcare revenue cycle platform",
        "diagnostic imaging center group",
    ],
    "back_office_management": [
        "ecommerce operations company",
        "property management company",
        "logistics coordination company",
        "customer support software company",
        "workflow automation platform",
        "facilities management company",
    ],
}

# Fallback major cities per country for static slice generation.
FALLBACK_CITIES: dict[str, list[str]] = {
    "US": ["Austin", "Chicago", "Boston", "Denver", "Seattle", "Atlanta"],
    "CA": ["Toronto", "Vancouver", "Montreal", "Calgary", "Ottawa", "Waterloo"],
    "GB": ["London", "Manchester", "Bristol", "Edinburgh", "Birmingham", "Leeds"],
    "IE": ["Dublin", "Cork", "Galway", "Limerick"],
    "DE": ["Munich", "Berlin", "Hamburg", "Frankfurt", "Stuttgart", "Cologne"],
    "NL": ["Amsterdam", "Rotterdam", "Utrecht", "Eindhoven", "The Hague", "Delft"],
    "CH": ["Zurich", "Geneva", "Basel", "Bern", "Lausanne"],
    "AT": ["Vienna", "Graz", "Linz", "Salzburg"],
    "BE": ["Brussels", "Antwerp", "Ghent", "Leuven"],
    "FR": ["Paris", "Lyon", "Toulouse", "Bordeaux", "Lille", "Nantes"],
    "SE": ["Stockholm", "Gothenburg", "Malmo", "Uppsala"],
    "DK": ["Copenhagen", "Aarhus", "Odense", "Aalborg"],
    "NO": ["Oslo", "Bergen", "Trondheim", "Stavanger"],
    "AU": ["Sydney", "Melbourne", "Brisbane", "Perth", "Adelaide", "Canberra"],
    "NZ": ["Auckland", "Wellington", "Christchurch"],
    "SG": ["Singapore"],
    "AE": ["Dubai", "Abu Dhabi", "Sharjah"],
    "IL": ["Tel Aviv", "Herzliya", "Jerusalem", "Haifa"],
    "IN": ["Bengaluru", "Pune", "Hyderabad", "Mumbai", "Chennai", "Gurugram"],
}


def _static_market_slices(
    industry: str,
    target_countries: list[str],
    count: int,
) -> list[MarketSlice]:
    """Build deterministic (sub-niche x city) slices without calling an LLM."""
    cfg = get_industry_config(industry)
    if cfg and cfg.get("sub_niches"):
        niches = cfg["sub_niches"]
    else:
        niches = FALLBACK_SUB_NICHES.get(
            industry.strip().lower(),
            [
                f"{industry} company",
                f"B2B {industry} provider",
                f"mid-sized {industry} business",
                f"{industry} platform",
                f"{industry} product company",
                f"regional {industry} firm",
            ],
        )
    slices: list[MarketSlice] = []
    for i in range(count):
        country = target_countries[i % len(target_countries)]
        iso = country_to_iso2(country) or ""
        cities = FALLBACK_CITIES.get(iso, [country])
        region = cities[(i // len(target_countries)) % len(cities)]
        niche = niches[i % len(niches)]
        slices.append(MarketSlice(sub_niche=niche, region_or_city=region, country=country))
    return slices


async def generate_market_slices(
    industry: str,
    target_countries: list[str],
    count: int,
    api_key: Optional[str] = None,
    model: Optional[str] = None,
) -> list[MarketSlice]:
    """Generate N distinct (sub-niche x city/region) market slices using Groq, with static fallback."""
    if not target_countries:
        raise ValueError("At least one target country is required.")
    if count < 1:
        raise ValueError("query_count must be at least 1.")

    groq_key = api_key or os.getenv("GROQ_API_KEY")
    groq_model = model or os.getenv("PRIMARY_LLM_MODEL", "llama-3.3-70b-versatile")
    if not groq_key:
        logger.info("GROQ_API_KEY not set; using static market slices.")
        return _static_market_slices(industry, target_countries, count)

    cfg = get_industry_config(industry)
    example_niches = (cfg["sub_niches"] if cfg else None) or FALLBACK_SUB_NICHES.get(industry.strip().lower(), [])
    examples_line = (
        f"Example valid company types for this category: {', '.join(example_niches[:4])}.\n"
        if example_niches
        else ""
    )

    prompt = (
        f"Generate exactly {count} distinct market slices to discover real small-to-mid-sized "
        f"companies (NOT job boards, NOT blogs, NOT staffing agencies, NOT giant MNCs).\n"
        f"Industry category: {cfg['label'] if cfg else industry}\n"
        f"Target countries: {', '.join(target_countries)}\n\n"
        f"{examples_line}"
        "IMPORTANT rules for sub_niche & city diversity:\n"
        "- Use real COMPANY TYPES or industry sectors (e.g. 'B2B fintech software company', "
        "'healthtech SaaS company', 'direct to consumer ecommerce brand', 'contract management SaaS company').\n"
        "- Do NOT use narrow internal tasks or workflows (NEVER use phrases like 'invoice processing', "
        "'vendor onboarding', 'expense reimbursement', or 'data entry').\n"
        "- Pair each slice with a DIFFERENT target country and a diverse major city (avoid defaulting "
        "only to San Francisco or Berlin; spread across hubs like Austin, Boston, Chicago, Toronto, "
        "London, Munich, Amsterdam, Sydney, Melbourne, Dublin, etc.).\n"
        "- Never repeat the same sub_niche, city, or country if enough target countries are provided.\n"
        'Return strict JSON: {"slices": [{"sub_niche": "...", "region_or_city": "...", "country": "..."}]}'
    )

    headers = {
        "Authorization": f"Bearer {groq_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": groq_model,
        "temperature": 0.4,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": "You return only valid JSON matching the requested schema."},
            {"role": "user", "content": prompt},
        ],
    }

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.post(GROQ_CHAT_URL, headers=headers, json=payload)
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"]
            raw_slices = json.loads(content).get("slices", [])
            slices = [MarketSlice(**item) for item in raw_slices[:count]]
            if slices:
                return slices
    except Exception as exc:
        logger.warning("Groq slice generation failed (%s); falling back to static slices.", exc)

    return _static_market_slices(industry, target_countries, count)


def build_serper_queries(
    slices: list[MarketSlice],
    industry: str,
    target_countries: list[str],
    employee_min: int,
    employee_max: int,
) -> list[SourceQuery]:
    """Build Serper queries scoped to public ATS hosts plus default company-type exclusions."""
    capped_max = cap_employee_max(employee_max)
    queries: list[SourceQuery] = []
    for i, sl in enumerate(slices):
        ats_host = ATS_HOSTS[i % len(ATS_HOSTS)]
        # Alternating ATS hosts + sub-niche/city avoids returning the same companies each round.
        query_text = f'site:{ats_host} "{sl.region_or_city}" {sl.sub_niche} {SERPER_EXCLUSION_CLAUSE}'
        queries.append(
            SourceQuery(
                source="serper",
                query_text=query_text,
                filters={"gl": (country_to_iso2(sl.country) or "").lower() or None},
                industry=industry,
                target_countries=target_countries,
                employee_min=employee_min,
                employee_max=capped_max,
                market_slice=sl,
            )
        )
    return queries


def build_exa_queries(
    slices: list[MarketSlice],
    industry: str,
    target_countries: list[str],
    employee_min: int,
    employee_max: int,
) -> list[SourceQuery]:
    """Build clean natural-language Exa queries with default eligibility qualifiers."""
    capped_max = cap_employee_max(employee_max)
    queries: list[SourceQuery] = []
    for sl in slices:
        query_text = (
            f"An independent {sl.sub_niche} based in {sl.region_or_city}, {sl.country} "
            f"with roughly {employee_min} to {capped_max} employees, {EXA_QUALIFIER_CLAUSE}"
        )
        iso = country_to_iso2(sl.country)
        queries.append(
            SourceQuery(
                source="exa",
                query_text=query_text,
                filters={"user_location": iso} if iso else {},
                industry=industry,
                target_countries=target_countries,
                employee_min=employee_min,
                employee_max=capped_max,
                market_slice=sl,
            )
        )
    return queries


def build_theirstack_queries(
    slices: list[MarketSlice],
    industry: str,
    target_countries: list[str],
    employee_min: int,
    employee_max: int,
) -> list[SourceQuery]:
    """Build deduplicated TheirStack /v1/companies/search filter queries using industry IDs and page slicing."""
    capped_max = cap_employee_max(employee_max)
    cfg = get_industry_config(industry)
    industry_ids = list(cfg["theirstack_industry_ids"]) if cfg and cfg.get("theirstack_industry_ids") else []
    queries: list[SourceQuery] = []
    seen_payload_keys: set[tuple] = set()

    for i, sl in enumerate(slices):
        iso = country_to_iso2(sl.country)
        country_codes = [iso] if iso else [c for country in target_countries if (c := country_to_iso2(country))]
        page = 0
        # Ensure every round sends a distinct payload (never duplicate the exact same page + filters).
        while (tuple(sorted(country_codes)), page) in seen_payload_keys:
            page += 1
        seen_payload_keys.add((tuple(sorted(country_codes)), page))

        ts_filters: dict = {
            "company_country_code_or": country_codes,
            "page": page,
            "industry_id_not": list(THEIRSTACK_EXCLUDED_INDUSTRY_IDS),
        }
        if industry_ids:
            ts_filters["industry_id_or"] = industry_ids

        queries.append(
            SourceQuery(
                source="theirstack",
                query_text=sl.sub_niche,
                filters=ts_filters,
                industry=industry,
                target_countries=target_countries,
                employee_min=employee_min,
                employee_max=capped_max,
                market_slice=sl,
            )
        )
    return queries


async def generate_source_queries(
    industry: str,
    target_countries: list[str],
    employee_min: int = 50,
    employee_max: int = 1000,
) -> SourceQueryBatch:
    """Generate a fixed batch of 3 shared market slices and format them separately for each source."""
    capped_max = cap_employee_max(employee_max)
    slices = await generate_market_slices(
        industry=industry,
        target_countries=target_countries,
        count=QUERIES_PER_SOURCE,
    )
    return SourceQueryBatch(
        serper=build_serper_queries(slices, industry, target_countries, employee_min, capped_max),
        exa=build_exa_queries(slices, industry, target_countries, employee_min, capped_max),
        theirstack=build_theirstack_queries(slices, industry, target_countries, employee_min, capped_max),
    )
