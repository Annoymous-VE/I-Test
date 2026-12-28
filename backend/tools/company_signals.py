import logging
import os
import re
from typing import Optional

import httpx
from dotenv import load_dotenv

from schemas.enrichment import CompanySignals

load_dotenv()

logger = logging.getLogger(__name__)

SERPER_URL = "https://google.serper.dev/search"

DISTRIBUTED_PATTERNS = (
    re.compile(r"workforce is distributed across\s+(\d+)\s+countries", re.IGNORECASE),
    re.compile(r"\b(remote[- ]first|fully[- ]remote|distributed team|global remote)\b", re.IGNORECASE),
)


def parse_signals_from_description(description: Optional[str]) -> CompanySignals:
    """Extract LinkedIn URL and distributed team signals already present in Exa description."""
    text = description or ""
    linkedin_match = re.search(
        r"(?:https?://)?(?:www\.)?linkedin\.com/company/[A-Za-z0-9\-_%]+",
        text,
        re.IGNORECASE,
    )
    linkedin_url = linkedin_match.group(0) if linkedin_match else None
    if linkedin_url and not linkedin_url.startswith("http"):
        linkedin_url = f"https://{linkedin_url}"

    distributed = False
    evidence = None
    for pat in DISTRIBUTED_PATTERNS:
        m = pat.search(text)
        if m:
            distributed = True
            evidence = m.group(0)
            break

    return CompanySignals(
        linkedin_url=linkedin_url,
        linkedin_found=bool(linkedin_url),
        distributed_team_signal=distributed,
        distributed_signal_evidence=evidence,
    )


async def collect_company_signals(
    company_name: str,
    domain: str,
    company_description: Optional[str] = None,
    apollo_signals: Optional[dict] = None,
    serper_key: Optional[str] = None,
) -> CompanySignals:
    """
    Build CompanySignals from existing description + Apollo enrichment,
    falling back to 1 Serper lookup only if LinkedIn URL is still missing.
    """
    signals = parse_signals_from_description(company_description)
    extra = apollo_signals or {}

    if not signals.linkedin_url and extra.get("linkedin_url"):
        signals.linkedin_url = str(extra["linkedin_url"]).strip()
        signals.linkedin_found = True

    if extra.get("employee_count") is not None:
        try:
            signals.employee_count_verified = int(extra["employee_count"])
        except (TypeError, ValueError):
            pass

    if not signals.linkedin_found:
        s_key = serper_key or os.getenv("SERPER_API_KEY")
        if s_key and company_name:
            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    resp = await client.post(
                        SERPER_URL,
                        headers={"X-API-KEY": s_key, "Content-Type": "application/json"},
                        json={"q": f'site:linkedin.com/company "{company_name}"', "num": 3},
                    )
                    if resp.status_code == 200:
                        for item in resp.json().get("organic", []):
                            link = (item.get("link") or "").strip()
                            if "linkedin.com/company/" in link.lower():
                                signals.linkedin_url = link
                                signals.linkedin_found = True
                                break
            except Exception as exc:
                logger.debug("[signals:linkedin] %s error: %s", domain, exc)

    return signals
