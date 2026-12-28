import asyncio
import logging
import os
from typing import Optional
from urllib.parse import urlsplit

import httpx
from dotenv import load_dotenv

from schemas.search_queries import SourceQuery
from schemas.search_results import CompanyCandidate
from tools.utils import extract_domain, is_redirect_url, normalize_url

load_dotenv()

logger = logging.getLogger(__name__)

SERPER_URL = "https://google.serper.dev/search"

# Public ATS hosts whose first path segment identifies the actual employer.
ATS_HOST_NAMES = {
    "boards.greenhouse.io",
    "jobs.lever.co",
    "jobs.ashbyhq.com",
    "apply.workable.com",
}


def _extract_ats_company(url: str) -> tuple[Optional[str], Optional[str]]:
    """Return (company_name, identifier_domain) from a public ATS board URL, if matched."""
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        if host not in ATS_HOST_NAMES:
            return None, None
        parts = [p for p in parsed.path.split("/") if p]
        if not parts:
            return None, None
        slug = parts[0].strip().lower()
        if not slug:
            return None, None
        name = slug.replace("-", " ").replace("_", " ").title()
        # Use host/slug as a stable dedup key so different companies on Greenhouse don't collide.
        return name, f"{host}/{slug}"
    except Exception:
        return None, None


class SerperSearchClient:
    """Async client for Serper discovery (ATS-scoped and company-footprint queries)."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        results_per_page: int = 10,
        max_pages: int = 2,
        max_retries: int = 2,
        timeout: float = 20.0,
    ):
        self.api_key = api_key or os.getenv("SERPER_API_KEY")
        self.results_per_page = min(max(results_per_page, 1), 100)
        self.max_pages = max(1, max_pages)
        self.max_retries = max(0, max_retries)
        self.timeout = timeout

    async def _request(self, client: httpx.AsyncClient, payload: dict) -> dict:
        headers = {
            "X-API-KEY": self.api_key or "",
            "Content-Type": "application/json",
        }
        for attempt in range(self.max_retries + 1):
            try:
                response = await client.post(SERPER_URL, headers=headers, json=payload, timeout=self.timeout)
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in (429, 500, 502, 503, 504) or attempt == self.max_retries:
                    raise
                await asyncio.sleep(min(2 ** attempt, 8))
            except (httpx.TimeoutException, httpx.NetworkError):
                if attempt == self.max_retries:
                    raise
                await asyncio.sleep(min(2 ** attempt, 8))
        return {}

    async def search(self, source_query: SourceQuery) -> list[CompanyCandidate]:
        """Run a Serper search and map organic results into clean CompanyCandidate records."""
        if not self.api_key:
            raise ValueError("SERPER_API_KEY is missing.")
        if not source_query.query_text.strip():
            raise ValueError("Serper query cannot be empty.")

        gl = source_query.filters.get("gl")
        organic_results: list[dict] = []

        async with httpx.AsyncClient() as client:
            for page in range(1, self.max_pages + 1):
                payload: dict = {
                    "q": source_query.query_text,
                    "num": self.results_per_page,
                    "page": page,
                    "hl": "en",
                }
                if gl:
                    payload["gl"] = gl
                data = await self._request(client, payload)
                items = data.get("organic", [])
                if not items:
                    break
                organic_results.extend(items)
                if len(items) < self.results_per_page:
                    break

        candidates: list[CompanyCandidate] = []
        seen_keys: set[str] = set()
        slice_country = source_query.market_slice.country if source_query.market_slice else None

        for item in organic_results:
            raw_url = (item.get("link") or "").strip()
            if not raw_url or is_redirect_url(raw_url):
                continue

            clean_url = normalize_url(raw_url)
            if not clean_url:
                continue

            ats_name, ats_key = _extract_ats_company(clean_url)
            if ats_key and ats_name:
                key = ats_key
                company_name = ats_name
                website = clean_url
            else:
                domain = extract_domain(clean_url)
                if not domain:
                    continue
                key = domain
                title = (item.get("title") or "").strip()
                company_name = title.split("|")[0].split(" - ")[0].strip()[:80] or domain.split(".")[0].title()
                # Always save the root homepage, never a deep blog/job path.
                website = f"https://{domain}"

            if key in seen_keys:
                continue
            seen_keys.add(key)

            snippet = (item.get("snippet") or "").strip() or None
            candidates.append(
                CompanyCandidate(
                    company_name=company_name,
                    website=website,
                    domain=key,
                    country=slice_country,
                    company_description=snippet,
                    source_urls=[clean_url],
                    source="serper",
                )
            )

        logger.info("[serper] '%s' -> %d raw candidates", source_query.query_text, len(candidates))
        return candidates


async def search_with_serper(source_query: SourceQuery) -> list[CompanyCandidate]:
    """Public helper to execute a single Serper SourceQuery."""
    client = SerperSearchClient()
    return await client.search(source_query)
