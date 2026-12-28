import logging
import os
from typing import Optional

import httpx
from dotenv import load_dotenv

from schemas.search_queries import SourceQuery
from schemas.search_results import CompanyCandidate
from tools.utils import extract_domain, normalize_url, parse_exa_profile

load_dotenv()

logger = logging.getLogger(__name__)

EXA_SEARCH_URL = "https://api.exa.ai/search"


class ExaSearchClient:
    """Async client for Exa semantic company search (category='company')."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        num_results: int = 20,
        timeout: float = 25.0,
    ):
        self.api_key = api_key or os.getenv("EXA_API_KEY")
        self.num_results = min(max(num_results, 1), 100)
        self.timeout = timeout

    async def search(self, source_query: SourceQuery) -> list[CompanyCandidate]:
        """Execute a natural-language Exa company search and map results to CompanyCandidate."""
        if not self.api_key:
            raise ValueError("EXA_API_KEY is missing.")
        if not source_query.query_text.strip():
            raise ValueError("Exa query cannot be empty.")

        headers = {
            "x-api-key": self.api_key,
            "Content-Type": "application/json",
        }
        payload: dict = {
            "query": source_query.query_text,
            "type": "auto",
            "category": "company",
            "numResults": self.num_results,
            "contents": {"highlights": True},
        }
        user_location = source_query.filters.get("user_location")
        if user_location:
            payload["userLocation"] = user_location

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(EXA_SEARCH_URL, headers=headers, json=payload)
            response.raise_for_status()
            data = response.json()

        candidates: list[CompanyCandidate] = []
        seen_domains: set[str] = set()

        for item in data.get("results", []):
            raw_url = (item.get("url") or "").strip()
            website = normalize_url(raw_url)
            domain = extract_domain(website) if website else None
            if not domain or domain in seen_domains:
                continue

            seen_domains.add(domain)
            title = (item.get("title") or "").strip()
            highlights = item.get("highlights") or []
            description = " ".join(h.strip() for h in highlights if h and h.strip()) or None
            profile = parse_exa_profile(description or "")

            company_name = (
                profile.get("company_name")
                or title.split("|")[0].split(" - ")[0].strip()[:80]
                or domain.split(".")[0].title()
            )
            candidates.append(
                CompanyCandidate(
                    company_name=company_name,
                    website=f"https://{domain}",
                    domain=domain,
                    country=profile.get("country"),
                    city=profile.get("city"),
                    industry=profile.get("industry"),
                    company_type=profile.get("company_type"),
                    founded_year=profile.get("founded_year"),
                    employee_count=profile.get("employee_count"),
                    company_description=description,
                    source_urls=[website],
                    source="exa",
                )
            )

        logger.info("[exa] '%s' -> %d raw candidates", source_query.query_text, len(candidates))
        return candidates


async def search_with_exa(source_query: SourceQuery) -> list[CompanyCandidate]:
    """Public helper to execute a single Exa SourceQuery."""
    client = ExaSearchClient()
    return await client.search(source_query)
