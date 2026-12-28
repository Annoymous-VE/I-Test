import asyncio
import logging
import os
from typing import Optional

import httpx
from dotenv import load_dotenv

from schemas.search_queries import SourceQuery
from schemas.search_results import CompanyCandidate
from tools.eligibility_rules import cap_employee_max
from tools.utils import country_to_iso2, extract_domain

load_dotenv()

logger = logging.getLogger(__name__)

THEIRSTACK_COMPANIES_URL = "https://api.theirstack.com/v1/companies/search"


class TheirStackSearchClient:
    """Async client for TheirStack /v1/companies/search (HQ country + headcount filters)."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        limit: int = 20,
        max_retries: int = 2,
        timeout: float = 25.0,
    ):
        self.api_key = api_key or os.getenv("THEIRSTACK_API_KEY")
        self.limit = min(max(limit, 1), 100)
        self.max_retries = max(0, max_retries)
        self.timeout = timeout

    def _build_payload(self, source_query: SourceQuery) -> dict:
        """Build a TheirStack /v1/companies/search payload from a SourceQuery."""
        payload: dict = {
            "page": int(source_query.filters.get("page", 0)),
            "limit": self.limit,
        }

        country_codes = source_query.filters.get("company_country_code_or") or [
            code for c in source_query.target_countries if (code := country_to_iso2(c))
        ]
        if country_codes:
            payload["company_country_code_or"] = country_codes

        if source_query.employee_min > 0:
            payload["min_employee_count"] = source_query.employee_min
        payload["max_employee_count"] = cap_employee_max(source_query.employee_max)

        industry_ids = source_query.filters.get("industry_id_or")
        if industry_ids:
            payload["industry_id_or"] = industry_ids

        excluded_industry_ids = source_query.filters.get("industry_id_not")
        if excluded_industry_ids:
            payload["industry_id_not"] = excluded_industry_ids

        return payload

    async def _request(self, client: httpx.AsyncClient, payload: dict) -> dict:
        headers = {
            "Authorization": f"Bearer {self.api_key or ''}",
            "Content-Type": "application/json",
        }
        for attempt in range(self.max_retries + 1):
            try:
                response = await client.post(
                    THEIRSTACK_COMPANIES_URL,
                    headers=headers,
                    json=payload,
                    timeout=self.timeout,
                )
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in (429, 500, 502, 503, 504) or attempt == self.max_retries:
                    raise
                retry_after = exc.response.headers.get("Retry-After")
                delay = int(retry_after) if retry_after and retry_after.isdigit() else min(2 ** (attempt + 1), 8)
                logger.warning("[theirstack] HTTP %d, retrying in %ds...", exc.response.status_code, delay)
                await asyncio.sleep(delay)
            except (httpx.TimeoutException, httpx.NetworkError):
                if attempt == self.max_retries:
                    raise
                await asyncio.sleep(min(2 ** attempt, 8))
        return {}

    async def search(self, source_query: SourceQuery) -> list[CompanyCandidate]:
        """Run a TheirStack company search and map results to CompanyCandidate."""
        if not self.api_key:
            raise ValueError("THEIRSTACK_API_KEY is missing.")

        payload = self._build_payload(source_query)
        async with httpx.AsyncClient() as client:
            data = await self._request(client, payload)

        candidates: list[CompanyCandidate] = []
        seen_domains: set[str] = set()

        for company in data.get("data", []):
            raw_domain = (company.get("domain") or "").strip().lower().removeprefix("www.")
            company_url = company.get("url") or (f"https://{raw_domain}" if raw_domain else "")
            domain = extract_domain(company_url) if company_url else (raw_domain or None)
            if not domain or domain in seen_domains:
                continue

            seen_domains.add(domain)
            company_name = (company.get("name") or domain.split(".")[0].title()).strip()
            website = f"https://{domain}"
            description = (
                company.get("long_description")
                or company.get("short_description")
                or company.get("description")
                or None
            )
            if description:
                description = description.strip()[:500]

            raw_founded = company.get("founded_year")
            founded_year = None
            if raw_founded is not None:
                try:
                    year_val = int(raw_founded)
                    if 1900 <= year_val <= 2030:
                        founded_year = year_val
                except (TypeError, ValueError):
                    founded_year = None

            candidates.append(
                CompanyCandidate(
                    company_name=company_name,
                    website=website,
                    domain=domain,
                    country=company.get("country") or company.get("country_code"),
                    city=company.get("city"),
                    industry=company.get("industry"),
                    company_type=(company.get("company_type") or company.get("type") or None),
                    founded_year=founded_year,
                    employee_count=company.get("employee_count"),
                    company_description=description,
                    source_urls=[website],
                    source="theirstack",
                )
            )

        logger.info("[theirstack] page=%d -> %d raw candidates", payload.get("page", 0), len(candidates))
        return candidates


async def search_with_theirstack(source_query: SourceQuery) -> list[CompanyCandidate]:
    """Public helper to execute a single TheirStack SourceQuery."""
    client = TheirStackSearchClient()
    return await client.search(source_query)
