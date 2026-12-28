import asyncio
import logging
from typing import Awaitable, Callable, Optional

from schemas.enrichment import CompanyEnrichment, CompanySignals, FundingInfo, JobPosting
from schemas.scoring import ScoredLead
from schemas.search_results import CompanyCandidate
from tools.company_signals import collect_company_signals
from tools.enrichment_storage import (
    load_job_history,
    save_job_history,
    save_scored_outputs,
    update_job_history,
)
from tools.funding_tool import collect_company_funding
from tools.job_tool import collect_company_jobs
from tools.scoring import score_company

logger = logging.getLogger(__name__)

JobCollectorFn = Callable[..., Awaitable[list[JobPosting]]]
FundingCollectorFn = Callable[..., Awaitable[tuple[FundingInfo, dict]]]
SignalCollectorFn = Callable[..., Awaitable[CompanySignals]]
ScoreFn = Callable[[CompanyCandidate, CompanyEnrichment], Awaitable[ScoredLead]]


async def enrich_and_score_company(
    company: CompanyCandidate,
    domain_history: dict[str, dict],
    theirstack_semaphore: asyncio.Semaphore,
    job_fn: JobCollectorFn = collect_company_jobs,
    funding_fn: FundingCollectorFn = collect_company_funding,
    signal_fn: SignalCollectorFn = collect_company_signals,
    score_fn: ScoreFn = score_company,
) -> ScoredLead:
    """
    Run job + funding tools in parallel for one company, merge signals,
    and compute the 7-criterion score. Never raises on partial tool failure.
    """
    domain = (company.domain or "").strip().lower()
    errors: dict[str, str] = {}

    job_res, funding_res = await asyncio.gather(
        job_fn(
            company_name=company.company_name,
            domain=domain,
            company_description=company.company_description,
            domain_history=domain_history,
            theirstack_semaphore=theirstack_semaphore,
        ),
        funding_fn(company_name=company.company_name, domain=domain),
        return_exceptions=True,
    )

    jobs: list[JobPosting] = []
    if isinstance(job_res, Exception):
        errors["job_tool"] = str(job_res)
        logger.warning("[enrich] job_tool failed for %s: %s", domain or company.company_name, job_res)
    else:
        jobs = job_res

    funding = FundingInfo(funding_status="unverified")
    apollo_signals: dict = {}
    if isinstance(funding_res, Exception):
        errors["funding_tool"] = str(funding_res)
        logger.warning("[enrich] funding_tool failed for %s: %s", domain or company.company_name, funding_res)
    else:
        funding, apollo_signals = funding_res

    try:
        signals = await signal_fn(
            company_name=company.company_name,
            domain=domain,
            company_description=company.company_description,
            apollo_signals=apollo_signals,
        )
    except Exception as exc:
        errors["company_signals"] = str(exc)
        signals = CompanySignals()

    enrichment = CompanyEnrichment(
        domain=domain,
        company_name=company.company_name,
        jobs=jobs,
        funding=funding,
        signals=signals,
        errors=errors,
    )
    return await score_fn(company, enrichment)


async def enrich_and_score_leads(
    companies: list[CompanyCandidate],
    batch_size: int = 5,
    theirstack_concurrency: int = 2,
    inter_batch_delay_sec: float = 1.0,
    save_outputs: bool = True,
) -> list[ScoredLead]:
    """
    Process leads in batches (default 5) where each company runs job + funding
    in parallel, guarded by rate-limit semaphores and brief inter-batch pacing.
    """
    if not companies:
        return []

    history = load_job_history()
    ts_semaphore = asyncio.Semaphore(max(1, theirstack_concurrency))
    scored_leads: list[ScoredLead] = []

    for batch_idx, start in enumerate(range(0, len(companies), max(1, batch_size))):
        if batch_idx > 0 and inter_batch_delay_sec > 0:
            await asyncio.sleep(inter_batch_delay_sec)

        chunk = companies[start : start + max(1, batch_size)]
        logger.info(
            "[Enrich Batch %d] Processing %d companies (%s)...",
            batch_idx + 1,
            len(chunk),
            ", ".join(c.domain or c.company_name for c in chunk),
        )

        results = await asyncio.gather(
            *(
                enrich_and_score_company(
                    company=c,
                    domain_history=history.get((c.domain or "").strip().lower(), {}),
                    theirstack_semaphore=ts_semaphore,
                )
                for c in chunk
            ),
            return_exceptions=True,
        )

        for company, res in zip(chunk, results):
            if isinstance(res, Exception):
                logger.warning("[Enrich] Unexpected failure for %s: %s", company.company_name, res)
                continue
            scored_leads.append(res)
            update_job_history(res.enrichment.domain, res.enrichment.jobs, history)

    if save_outputs and scored_leads:
        save_job_history(history)
        csv_path, json_path = save_scored_outputs(scored_leads)
        logger.info("Saved %d scored leads -> %s | %s", len(scored_leads), csv_path, json_path)

    return scored_leads
