import asyncio
import json
import logging
import os
from collections import Counter
from typing import Optional

import httpx
from dotenv import load_dotenv

from industries import get_industry_config
from schemas.search_results import ClassificationResult, CompanyCandidate
from tools.eligibility_rules import cap_employee_max

load_dotenv()

logger = logging.getLogger(__name__)

GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"

ALLOWED_REASONS = (
    "none",
    "job_board",
    "mnc_or_enterprise",
    "consulting_or_staffing",
    "freelancer_marketplace",
    "no_website",
    "blog_or_media",
    "vc_or_directory",
    "academic_or_gov",
    "personal_site",
    "wrong_industry",
    "wrong_country",
    "wrong_size",
)


# Keywords that mark decision-critical lines buried deep inside Exa profiles.
CRUCIAL_LINE_KEYWORDS = (
    "industry:",
    "type:",
    "stock symbols:",
    "acquired by:",
    "part of ",
    "subsidiary",
    "public company",
    "consulting",
    "consultancy",
    "staffing",
    "recruiting",
    "outsourcing",
    "offshoring",
    "nearshore",
    "staff augmentation",
    "agency",
    "agencies",
    "government",
    "headquartered in",
    "headquarters:",
    "employees:",
)


def _extract_crucial_excerpt(description: str, max_chars: int = 1200) -> str:
    """Keep the opening summary plus any buried ownership/type/consulting lines for Groq."""
    text = (description or "").strip()
    if len(text) <= max_chars:
        return text

    head = text[:700]
    extra_lines: list[str] = []
    seen: set[str] = set()
    for line in text[700:].splitlines():
        cleaned = line.strip()
        lowered = cleaned.lower()
        if cleaned and any(kw in lowered for kw in CRUCIAL_LINE_KEYWORDS) and lowered not in seen:
            seen.add(lowered)
            extra_lines.append(cleaned)

    if not extra_lines:
        return text[:max_chars]

    combined = f"{head}\n...\n" + "\n".join(extra_lines)
    return combined[:max_chars]


def _build_classifier_prompt(
    batch: list[CompanyCandidate],
    target_industry: str,
    target_countries: list[str],
    employee_min: int,
    employee_max: int,
) -> str:
    items = [
        {
            "domain": c.domain,
            "company_name": c.company_name,
            "country": c.country,
            "industry": c.industry,
            "employee_count": c.employee_count,
            "description": _extract_crucial_excerpt(c.company_description or "", max_chars=1200),
            "sample_url": c.source_urls[0] if c.source_urls else c.website,
        }
        for c in batch
    ]

    normalized_industry = target_industry.strip().lower()
    cfg = get_industry_config(normalized_industry)
    if cfg and cfg.get("classifier_guidance"):
        industry_rule = f"- Industry fit ({cfg['label']}): {cfg['classifier_guidance']}\n"
    elif normalized_industry == "back_office_management":
        industry_rule = (
            "- Industry fit (back_office_management): Accept real independent mid-sized B2B operating "
            "companies that have meaningful back-office/admin/support/operations teams (e.g., e-commerce, "
            "property management, logistics, distribution, facilities, operations-heavy product/SaaS firms). "
            "Do NOT reject them as 'wrong_industry' just because their description does not literally say 'back office'. "
            "Still strictly reject staffing/outsourcing agencies, job boards, blogs, MNCs, and public companies.\n"
        )
    else:
        industry_rule = (
            f"- Reject as 'wrong_industry' only if the company is clearly outside the broad '{target_industry}' category.\n"
        )

    return (
        "You are a strict B2B company lead classifier.\n"
        f"Target industry: {target_industry}\n"
        f"Target countries: {', '.join(target_countries)}\n"
        f"Target employee range: {employee_min} to {cap_employee_max(employee_max)} (hard max 1000)\n\n"
        "For EACH candidate below, decide status ('passed' or 'failed') and reason "
        f"from ONLY this fixed list: {', '.join(ALLOWED_REASONS)}.\n"
        "- Mark 'passed' with reason 'none' ONLY for real, independent, privately held small/mid-sized employers.\n"
        "- Reject as 'mnc_or_enterprise': public companies (e.g. 'Type: Public company', 'Stock Symbols:'), "
        "subsidiaries or divisions of large corporations (e.g. 'now part of ...', 'Acquired by: ...' a larger group), "
        "or giant enterprises/unicorns.\n"
        "- Reject as 'consulting_or_staffing': staffing, recruiting, HR, outsourcing, offshoring, nearshore, "
        "staff-augmentation/body-shop firms, consulting/advisory/implementation firms, services firms, "
        "solutions firms, and agencies (marketing, recruitment, dev, design, IT, etc.). "
        "(Keep true product/SaaS/hardware companies even if their directory label says 'IT Services and IT Consulting'.)\n"
        "- Reject as 'freelancer_marketplace': marketplaces or platforms connecting freelancers, gigs, or contractors.\n"
        "- Reject as 'no_website': missing, fake, ghost, or ATS-only job portal URL with no real company website.\n"
        "- Reject as 'academic_or_gov': universities, research labs, PhD portals, and government organizations/agencies.\n"
        f"{industry_rule}"
        "- Reject job boards, blogs/news/listicles, VC/startup directories, personal portfolios/sites, "
        "and candidates clearly outside the target country or size (max 1000 employees).\n"
        "- Set 'cleaned_company_name' to the real company name if the current name looks like a job title or headline.\n\n"
        f"Candidates:\n{json.dumps(items, ensure_ascii=False)}\n\n"
        'Return strict JSON: {"results": [{"domain": "...", "status": "passed|failed", '
        '"reason": "...", "cleaned_company_name": "... or null"}]}'
    )


async def classify_candidates_batch(
    candidates: list[CompanyCandidate],
    target_industry: str,
    target_countries: list[str],
    employee_min: int,
    employee_max: int,
    batch_size: int = 8,
    api_key: Optional[str] = None,
    model: Optional[str] = None,
) -> tuple[list[CompanyCandidate], dict[str, int]]:
    """
    Classify candidates in batches using Groq and return:
    (accepted_candidates, rejected_reason_counts).
    """
    if not candidates:
        return [], {}

    groq_key = api_key or os.getenv("GROQ_API_KEY")
    groq_model = model or os.getenv("PRIMARY_LLM_MODEL", "llama-3.3-70b-versatile")
    if not groq_key:
        logger.warning("GROQ_API_KEY is missing; skipping LLM classification and passing candidates through.")
        return candidates, {}

    headers = {
        "Authorization": f"Bearer {groq_key}",
        "Content-Type": "application/json",
    }
    accepted: list[CompanyCandidate] = []
    rejected_counts: Counter[str] = Counter()
    max_retries = 3

    async with httpx.AsyncClient(timeout=30.0) as client:
        for batch_index, start in enumerate(range(0, len(candidates), batch_size)):
            if batch_index > 0:
                # Brief pause between batches to stay inside Groq's rate limit.
                await asyncio.sleep(1.5)

            chunk = candidates[start : start + batch_size]
            prompt = _build_classifier_prompt(
                chunk,
                target_industry=target_industry,
                target_countries=target_countries,
                employee_min=employee_min,
                employee_max=employee_max,
            )
            payload = {
                "model": groq_model,
                "temperature": 0.0,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": "You return only valid JSON matching the requested schema."},
                    {"role": "user", "content": prompt},
                ],
            }

            by_domain: dict[str, ClassificationResult] | None = None
            for attempt in range(max_retries + 1):
                try:
                    response = await client.post(GROQ_CHAT_URL, headers=headers, json=payload)
                    response.raise_for_status()
                    content = response.json()["choices"][0]["message"]["content"]
                    raw_results = json.loads(content).get("results", [])
                    by_domain = {
                        str(r.get("domain", "")).strip().lower(): ClassificationResult(**r)
                        for r in raw_results
                        if r.get("domain")
                    }
                    break
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code not in (429, 500, 502, 503, 504) or attempt == max_retries:
                        logger.warning("Groq classification failed for batch (%s); failing closed.", exc)
                        break
                    retry_after = exc.response.headers.get("Retry-After")
                    delay = (
                        int(retry_after)
                        if retry_after and retry_after.isdigit()
                        else min(2 ** (attempt + 1), 10)
                    )
                    logger.warning("Groq HTTP %d, retrying batch in %ds...", exc.response.status_code, delay)
                    await asyncio.sleep(delay)
                except Exception as exc:
                    if attempt == max_retries:
                        logger.warning("Groq classification failed for batch (%s); failing closed.", exc)
                        break
                    await asyncio.sleep(min(2 ** attempt, 8))

            # Fail closed: never let unverified candidates into the output sheet.
            if by_domain is None:
                rejected_counts["classifier_error"] += len(chunk)
                continue

            for candidate in chunk:
                key = (candidate.domain or "").strip().lower()
                verdict = by_domain.get(key)
                if not verdict:
                    # If the model omitted a candidate, reject safely so junk doesn't sneak in.
                    rejected_counts["unclassified"] += 1
                    continue

                if verdict.status == "passed":
                    cleaned_name = (verdict.cleaned_company_name or "").strip()
                    if cleaned_name:
                        candidate = candidate.model_copy(update={"company_name": cleaned_name})
                    accepted.append(candidate)
                else:
                    rejected_counts[verdict.reason] += 1

    return accepted, dict(rejected_counts)
