import asyncio
import json
import logging
import os
import re
from collections import Counter
from datetime import datetime
from typing import Optional

import httpx
from dotenv import load_dotenv

from roles import SERVICE_CATEGORIES
from schemas.enrichment import CompanyEnrichment, JobPosting
from schemas.scoring import (
    CriterionScore,
    EnrichmentChecks,
    LeadScore,
    LeadTier,
    RoleExecutionVerdict,
    ScoredLead,
    SemanticJobAnalysis,
)
from schemas.search_results import CompanyCandidate
from tools.enrichment_storage import normalize_job_title

load_dotenv()

logger = logging.getLogger(__name__)

GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"

# Prevent concurrent batches from bursting Groq's sliding-window TPM limit.
_GROQ_SEM_BY_LOOP: dict[int, asyncio.Semaphore] = {}
GROQ_SCORE_PACE_SEC = 1.2

JOB_SIGNAL_KEYWORDS = (
    "responsibilities",
    "what you'll do",
    "what you will do",
    "volume",
    "growing",
    "expanding",
    "scale",
    "scaling",
    "backlog",
    "queue",
    "ticket",
    "onboarding",
    "inbound",
    "workload",
    "remote",
    "hybrid",
    "distributed",
    "support",
    "client",
    "customer",
)

JOB_BOILERPLATE_PATTERN = re.compile(
    r"(equal opportunity employer|without regard to race|protected veteran|accommodation for disabilities|"
    r"401\(k\)|medical,\s*dental|dental and vision|privacy policy|cookie policy|terms of service)",
    re.IGNORECASE,
)


def _get_groq_semaphore() -> asyncio.Semaphore:
    """Return a per-event-loop semaphore(1) so Groq calls run sequentially."""
    loop_id = id(asyncio.get_running_loop())
    sem = _GROQ_SEM_BY_LOOP.get(loop_id)
    if sem is None:
        sem = asyncio.Semaphore(1)
        _GROQ_SEM_BY_LOOP[loop_id] = sem
    return sem


def extract_job_signal_excerpt(description: str, max_chars: int = 1200) -> str:
    """
    Keep high-signal job details without blind truncation:
    - Always keeps the opening role summary
    - Preserves sentences/lines mentioning responsibilities, volume/scale pain, or remote cues
    - Strips EEO/benefits/legal boilerplate that wastes tokens
    """
    text = (description or "").strip()
    if not text:
        return ""
    if len(text) <= max_chars:
        return JOB_BOILERPLATE_PATTERN.sub("", text).strip()

    # Split into sentence-like chunks so single-line TheirStack blobs stay filterable.
    chunks = [c.strip() for c in re.split(r"(?<=[.!?])\s+|\n+", text) if c.strip()]
    clean_chunks = [c for c in chunks if not JOB_BOILERPLATE_PATTERN.search(c)]
    if not clean_chunks:
        clean_chunks = chunks

    head_parts: list[str] = []
    head_len = 0
    used_indices: set[int] = set()
    for idx, ch in enumerate(clean_chunks):
        if head_len >= 500:
            break
        head_parts.append(ch)
        head_len += len(ch) + 1
        used_indices.add(idx)

    signal_parts: list[str] = []
    for idx, ch in enumerate(clean_chunks):
        if idx in used_indices:
            continue
        low = ch.lower()
        if any(kw in low for kw in JOB_SIGNAL_KEYWORDS):
            signal_parts.append(ch)

    combined = " ".join(head_parts)
    if signal_parts:
        combined = f"{combined} ... " + " ".join(signal_parts)
    return combined[:max_chars]

CORE_INDUSTRY_PATTERN = re.compile(
    r"\b(saas|software|tech|technology|cloud|cybersecurity|developer tools|e-commerce|ecommerce|online retail|computer software|internet)\b",
    re.IGNORECASE,
)
ADJACENT_INDUSTRY_PATTERN = re.compile(
    r"\b(fintech|financial services|healthtech|healthcare|digital health|medical|legaltech|legal|insurtech)\b",
    re.IGNORECASE,
)


def _canonical_role_bucket(title: str) -> str:
    """Strip location/work-mode tags so same-role postings group accurately."""
    cleaned = re.sub(r"\([^)]*\)", " ", (title or "").lower())
    cleaned = re.sub(r"\b(remote|hybrid|onsite|on-site|us|usa|uk|eu|apac|full[- ]time|part[- ]time)\b", " ", cleaned)
    return normalize_job_title(cleaned)


def _days_since(date_str: Optional[str], ref_date: Optional[datetime] = None) -> Optional[int]:
    if not date_str:
        return None
    try:
        dt = datetime.strptime(date_str[:10], "%Y-%m-%d")
        anchor = ref_date or datetime.now()
        return max(0, (anchor - dt).days)
    except ValueError:
        return None


async def analyze_jobs_semantically(
    company_name: str,
    jobs: list[JobPosting],
    api_key: Optional[str] = None,
    model: Optional[str] = None,
) -> SemanticJobAnalysis:
    """
    Single batched Groq call per company to evaluate:
    1. Execution signal (0-3) per job role against VE deliverable roles in roles.py
    2. Operational pain language in job descriptions for buying trigger
    """
    if not jobs:
        return SemanticJobAnalysis()

    groq_key = api_key or os.getenv("GROQ_API_KEY")
    groq_model = model or os.getenv("PRIMARY_LLM_MODEL", "llama-3.3-70b-versatile")
    if not groq_key:
        logger.warning("GROQ_API_KEY missing; returning empty semantic job analysis.")
        return SemanticJobAnalysis()

    role_catalog = {k: v[:12] for k, v in SERVICE_CATEGORIES.items()}
    compact_jobs = [
        {
            "title": j.title,
            "description": extract_job_signal_excerpt(j.description, max_chars=1200),
            "work_mode": j.work_mode,
        }
        for j in jobs[:12]
    ]

    prompt = (
        "You evaluate job postings for a Virtual Employee (VE) B2B staffing/remote-talent business.\n"
        f"VE Deliverable Role Categories:\n{json.dumps(role_catalog)}\n\n"
        "Score EACH job posting for Execution Signal (0-3):\n"
        "- 3: Role is directly deliverable by VE (matches or closely maps to the VE categories above)\n"
        "- 2: Role is close to VE delivery but needs slight domain/company context\n"
        "- 1: Role is borderline (e.g., junior project manager, support team lead)\n"
        "- 0: Role is strategic, executive leadership, or senior architecture (e.g., VP, C-level, Principal Architect)\n\n"
        "Also inspect the job descriptions for operational scaling pain:\n"
        "- strong_jd_pain=true ONLY if JD explicitly mentions scaling/volume pain such as "
        "'ticket volume is growing', 'expanding customer base', 'onboarding new clients at scale', "
        "'handling increasing inbound volume', or clear backlog pressure.\n"
        "- moderate_jd_pain=true if JD has moderate growth/ops context without strong pain language.\n\n"
        f"Company: {company_name}\n"
        f"Jobs:\n{json.dumps(compact_jobs, ensure_ascii=False)}\n\n"
        'Return strict JSON: {"role_verdicts": [{"title": string, "score": 0|1|2|3, '
        '"matched_category": string|null, "reason": string}], '
        '"strong_jd_pain": bool, "moderate_jd_pain": bool, "pain_evidence": string|null}'
    )

    headers = {"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"}
    payload = {
        "model": groq_model,
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": "Return only valid JSON matching the requested schema."},
            {"role": "user", "content": prompt},
        ],
    }

    sem = _get_groq_semaphore()
    async with sem:
        try:
            async with httpx.AsyncClient(timeout=35.0) as client:
                max_retries = 4
                for attempt in range(max_retries + 1):
                    resp = await client.post(GROQ_CHAT_URL, headers=headers, json=payload)
                    if resp.status_code in (429, 500, 502, 503, 504) and attempt < max_retries:
                        retry_after = resp.headers.get("Retry-After")
                        delay = (
                            float(retry_after)
                            if retry_after and re.match(r"^\d+(?:\.\d+)?$", retry_after.strip())
                            else min(2 ** (attempt + 1), 15)
                        )
                        logger.warning(
                            "[scoring:llm] %s HTTP %d, retrying in %.1fs (attempt %d/%d)",
                            company_name,
                            resp.status_code,
                            delay,
                            attempt + 1,
                            max_retries,
                        )
                        await asyncio.sleep(delay)
                        continue
                    if resp.status_code == 400 and "response_format" in payload:
                        # Retry once without strict json_object mode if Groq rejected the JSON constraint.
                        logger.warning(
                            "[scoring:llm] %s HTTP 400 (%s); retrying without response_format",
                            company_name,
                            resp.text[:200],
                        )
                        fallback_payload = {k: v for k, v in payload.items() if k != "response_format"}
                        resp = await client.post(GROQ_CHAT_URL, headers=headers, json=fallback_payload)
                        if resp.status_code == 200:
                            text = resp.json()["choices"][0]["message"]["content"]
                            match = re.search(r"\{.*\}", text, re.DOTALL)
                            if match:
                                await asyncio.sleep(GROQ_SCORE_PACE_SEC)
                                return SemanticJobAnalysis(**json.loads(match.group(0)))
                    resp.raise_for_status()
                    raw = json.loads(resp.json()["choices"][0]["message"]["content"])
                    await asyncio.sleep(GROQ_SCORE_PACE_SEC)
                    return SemanticJobAnalysis(**raw)
        except Exception as exc:
            logger.warning("[scoring:llm] %s failed: %s", company_name, exc)

    return SemanticJobAnalysis(pain_evidence="__llm_failed__")


def score_execution_signal(semantic: SemanticJobAnalysis, jobs: list[JobPosting]) -> CriterionScore:
    """Criterion 1 (0-3): Best VE-deliverable role match across active postings."""
    if not jobs:
        return CriterionScore(score=0, max_score=3, reason="No active job postings found")
    if not semantic.role_verdicts:
        if semantic.pain_evidence == "__llm_failed__":
            return CriterionScore(score=0, max_score=3, reason="LLM scoring error (429/failure) — retry needed")
        return CriterionScore(score=0, max_score=3, reason="No semantic role verdicts available")

    best = max(semantic.role_verdicts, key=lambda v: v.score)
    cat = f" [{best.matched_category}]" if best.matched_category else ""
    return CriterionScore(
        score=best.score,
        max_score=3,
        reason=f"Best match '{best.title}'{cat}: {best.reason or 'scored by role fit'}",
    )


def score_hiring_intent(jobs: list[JobPosting], ref_date: Optional[datetime] = None) -> CriterionScore:
    """Criterion 2 (0-3): Same-role volume + 60-day reposts + 45-day open roles."""
    if not jobs:
        return CriterionScore(score=0, max_score=3, reason="No active jobs found")

    counts = Counter(_canonical_role_bucket(j.title) for j in jobs if _canonical_role_bucket(j.title))
    max_same = max(counts.values()) if counts else 0

    reposted_60d = any(
        j.repost and ((age := _days_since(j.date_posted, ref_date)) is None or age <= 60)
        for j in jobs
    )
    open_45_plus = any(
        (age := _days_since(j.date_posted, ref_date)) is not None and age >= 45
        for j in jobs
    )

    if max_same >= 3 and reposted_60d:
        return CriterionScore(score=3, max_score=3, reason=f"{max_same} same-role postings + reposted within 60d")
    if max_same >= 3 or reposted_60d:
        why = f"{max_same} same-role postings" if max_same >= 3 else "reposted within 60d"
        return CriterionScore(score=2, max_score=3, reason=why)
    if max_same == 2 or open_45_plus:
        why = "2 same-role postings" if max_same == 2 else "role open 45+ days"
        return CriterionScore(score=1, max_score=3, reason=why)
    return CriterionScore(score=0, max_score=3, reason="Single fresh or non-similar postings only")


def score_industry_fit(company: CompanyCandidate, enrichment: CompanyEnrichment) -> CriterionScore:
    """Criterion 3 (0-2): Industry tier + employee size band (50-300 ideal) + funding stage."""
    ind_text = f"{company.industry or ''} {company.company_description or ''}"
    is_adjacent = bool(ADJACENT_INDUSTRY_PATTERN.search(ind_text))
    is_core = bool(CORE_INDUSTRY_PATTERN.search(ind_text)) and not is_adjacent

    emp = enrichment.signals.employee_count_verified or company.employee_count
    in_ideal_size = emp is not None and 50 <= emp <= 300
    in_near_size = emp is not None and ((30 <= emp < 50) or (300 < emp <= 600))
    out_of_size = emp is not None and (emp < 30 or emp > 600)

    f = enrichment.funding
    stage_text = (f.latest_round_type or "").lower()
    strong_funding = (
        f.funding_status == "bootstrapped"
        or (f.funding_status == "verified" and any(s in stage_text for s in ("series a", "series b", "venture")))
        or (f.funding_status == "verified" and (f.total_raised_usd or 0) >= 3_000_000)
    )
    weak_or_unverified = f.funding_status in ("unverified", "partial", "none")

    if is_core and (in_ideal_size or emp is None) and strong_funding:
        return CriterionScore(score=2, max_score=2, reason="Core SaaS/tech/e-com, ideal size & verified funding")
    if out_of_size and not (is_core or is_adjacent):
        return CriterionScore(score=0, max_score=2, reason=f"Industry & size ({emp}) outside target")
    if (is_core or is_adjacent) and (in_ideal_size or in_near_size or emp is None):
        return CriterionScore(
            score=1,
            max_score=2,
            reason="Adjacent industry, near size band, or unverified/partial funding",
        )
    if weak_or_unverified and not is_core:
        return CriterionScore(score=0, max_score=2, reason="Poor industry fit and unverified funding")
    return CriterionScore(score=0, max_score=2, reason="Outside target industry, size, or funding profile")


def score_remote_readiness(enrichment: CompanyEnrichment) -> CriterionScore:
    """Criterion 4 (0-2): Explicit 'Remote' job + distributed team signal."""
    has_remote_job = any(j.work_mode == "remote" for j in enrichment.jobs)
    has_distributed = enrichment.signals.distributed_team_signal

    if has_remote_job and has_distributed:
        return CriterionScore(
            score=2,
            max_score=2,
            reason=f"Remote role + distributed signal ({enrichment.signals.distributed_signal_evidence})",
        )
    if has_remote_job:
        return CriterionScore(score=1, max_score=2, reason="Remote role stated, no extra distributed signal")
    return CriterionScore(score=0, max_score=2, reason="No explicit Remote role stated")


def score_buying_trigger(
    enrichment: CompanyEnrichment,
    semantic: SemanticJobAnalysis,
    exec_score: int,
    ref_date: Optional[datetime] = None,
) -> CriterionScore:
    """Criterion 5 (0-3): Recent funding (12/24m) + execution hiring / repost 45d / JD pain."""
    funding_days = _days_since(enrichment.funding.latest_round_date, ref_date)
    funded_12m = funding_days is not None and funding_days <= 365
    funded_24m = funding_days is not None and funding_days <= 730
    active_exec = exec_score >= 2 and len(enrichment.jobs) > 0

    repost_45d = any(
        j.repost and ((age := _days_since(j.date_posted, ref_date)) is None or age <= 45)
        for j in enrichment.jobs
    )
    open_45_plus = any(
        (age := _days_since(j.date_posted, ref_date)) is not None and age >= 45
        for j in enrichment.jobs
    )

    if funded_12m and active_exec:
        return CriterionScore(score=3, max_score=3, reason="Funded within 12 months + active execution hiring")
    if funded_24m or repost_45d or semantic.strong_jd_pain:
        reasons = []
        if funded_24m:
            reasons.append("funded within 24m")
        if repost_45d:
            reasons.append("reposted within 45d")
        if semantic.strong_jd_pain:
            reasons.append(f"JD pain ({semantic.pain_evidence or 'scaling volume'})")
        return CriterionScore(score=2, max_score=3, reason=", ".join(reasons))
    if open_45_plus or semantic.moderate_jd_pain:
        why = "role open 45+ days" if open_45_plus else "moderate JD growth context"
        return CriterionScore(score=1, max_score=3, reason=why)
    return CriterionScore(score=0, max_score=3, reason="No identifiable buying trigger")


def score_repost_bonus(jobs: list[JobPosting]) -> CriterionScore:
    """Criterion 6 (0-2): Confirmed repost (2) vs suspected repost (1) vs none (0)."""
    confirmed = [j for j in jobs if j.repost]
    if confirmed:
        return CriterionScore(
            score=2,
            max_score=2,
            reason=confirmed[0].repost_evidence or "Confirmed reposted role",
        )
    suspected = [j for j in jobs if (j.repost_evidence or "").startswith("suspected_")]
    if suspected:
        return CriterionScore(score=1, max_score=2, reason="Suspected repost (cross-source title match)")
    return CriterionScore(score=0, max_score=2, reason="No repost evidence")


def score_enrichment_confidence(enrichment: CompanyEnrichment) -> tuple[CriterionScore, EnrichmentChecks]:
    """Criterion 7 (0-2): Alignment across 3 checks (Funding, LinkedIn Profile, Jobs/Career)."""
    funding_ok = enrichment.funding.funding_status in ("verified", "partial", "bootstrapped")
    linkedin_ok = enrichment.signals.linkedin_found
    jobs_ok = len(enrichment.jobs) > 0

    checks = EnrichmentChecks(funding=funding_ok, linkedin_profile=linkedin_ok, jobs_or_career=jobs_ok)
    passed = sum([funding_ok, linkedin_ok, jobs_ok])

    if passed == 3:
        return CriterionScore(score=2, max_score=2, reason="All 3 enrichment checks aligned"), checks
    if passed == 2:
        return CriterionScore(score=1, max_score=2, reason="2 of 3 enrichment checks completed"), checks
    return CriterionScore(score=0, max_score=2, reason=f"Only {passed} of 3 enrichment checks found"), checks


def tier_from_score(total_score: int) -> LeadTier:
    """Map a 0-17 lead score to the Step 6 Decision/Priority tier."""
    if total_score >= 13:
        return "high"       # 13-17: KEEP / HIGH
    if total_score >= 9:
        return "medium"     # 9-12:  KEEP / MEDIUM
    if total_score >= 6:
        return "watchlist"  # 6-8:   WATCHLIST / MONITOR
    return "reject"         # < 6:   REJECT


def compute_lead_score(
    company: CompanyCandidate,
    enrichment: CompanyEnrichment,
    semantic: SemanticJobAnalysis,
    ref_date: Optional[datetime] = None,
) -> LeadScore:
    """Assemble the complete 7-criterion LeadScore (0-17)."""
    c1 = score_execution_signal(semantic, enrichment.jobs)
    c2 = score_hiring_intent(enrichment.jobs, ref_date=ref_date)
    c3 = score_industry_fit(company, enrichment)
    c4 = score_remote_readiness(enrichment)
    c5 = score_buying_trigger(enrichment, semantic, exec_score=c1.score, ref_date=ref_date)
    c6 = score_repost_bonus(enrichment.jobs)
    c7, checks = score_enrichment_confidence(enrichment)

    total = c1.score + c2.score + c3.score + c4.score + c5.score + c6.score + c7.score
    tier: LeadTier = tier_from_score(total)

    return LeadScore(
        execution_signal=c1,
        hiring_intent=c2,
        industry_fit=c3,
        remote_readiness=c4,
        buying_trigger=c5,
        repost_bonus=c6,
        enrichment_confidence=c7,
        total_score=total,
        tier=tier,
        enrichment_checks=checks,
    )


async def score_company(
    company: CompanyCandidate,
    enrichment: CompanyEnrichment,
) -> ScoredLead:
    """Run the 1 batched Groq semantic call (if jobs exist) + deterministic scoring."""
    semantic = await analyze_jobs_semantically(company.company_name, enrichment.jobs)
    lead_score = compute_lead_score(company, enrichment, semantic)
    return ScoredLead(company=company, enrichment=enrichment, score=lead_score)
