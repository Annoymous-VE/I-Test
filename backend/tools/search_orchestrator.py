import asyncio
import logging
from typing import Awaitable, Callable

from schemas.search_queries import SourceQuery, SourceQueryBatch
from schemas.search_results import CompanyCandidate
from tools.classifier import classify_candidates_batch
from tools.eligibility_rules import (
    cap_employee_max,
    check_excluded_company_type,
    filter_verified_websites,
    has_candidate_company_website,
    is_within_founded_age_range,
)
from tools.search_exa import search_with_exa
from tools.search_serper import search_with_serper
from tools.search_theirstack import search_with_theirstack
from tools.utils import country_to_iso2, is_matching_country, is_within_employee_range, parse_exa_profile

logger = logging.getLogger(__name__)

SourceFn = Callable[[SourceQuery], Awaitable[list[CompanyCandidate]]]
ClassifyFn = Callable[..., Awaitable[tuple[list[CompanyCandidate], dict[str, int]]]]

DEFAULT_SOURCES: dict[str, SourceFn] = {
    "serper": search_with_serper,
    "exa": search_with_exa,
    "theirstack": search_with_theirstack,
}


def _merge_candidate(existing: CompanyCandidate, incoming: CompanyCandidate) -> CompanyCandidate:
    """Merge two CompanyCandidate records for the same domain, preferring non-empty fields."""
    merged_urls = list(dict.fromkeys([*existing.source_urls, *incoming.source_urls]))
    descriptions = [d for d in [existing.company_description, incoming.company_description] if d]
    merged_desc = " | ".join(dict.fromkeys(descriptions)) or None
    sources = [s for s in [existing.source, incoming.source] if s]
    merged_source = ",".join(dict.fromkeys(sources)) or None

    return CompanyCandidate(
        company_name=existing.company_name or incoming.company_name,
        website=existing.website or incoming.website,
        domain=existing.domain or incoming.domain,
        country=existing.country or incoming.country,
        city=existing.city or incoming.city,
        industry=existing.industry or incoming.industry,
        company_type=existing.company_type or incoming.company_type,
        founded_year=existing.founded_year if existing.founded_year is not None else incoming.founded_year,
        employee_count=existing.employee_count if existing.employee_count is not None else incoming.employee_count,
        company_description=merged_desc,
        source_urls=merged_urls,
        source=merged_source,
    )


def _dedupe_round(
    raw_candidates: list[CompanyCandidate],
    seen_domains: set[str],
) -> tuple[list[CompanyCandidate], int]:
    """Deduplicate within the current round and skip domains already seen in earlier rounds/runs."""
    by_key: dict[str, CompanyCandidate] = {}
    duplicates = 0

    for candidate in raw_candidates:
        key = (candidate.domain or candidate.company_name).strip().lower()
        if not key or key in seen_domains:
            duplicates += 1
            continue
        if key in by_key:
            duplicates += 1
            by_key[key] = _merge_candidate(by_key[key], candidate)
        else:
            by_key[key] = candidate

    seen_domains.update(by_key.keys())
    return list(by_key.values()), duplicates


def _apply_safety_checks(
    candidates: list[CompanyCandidate],
    target_countries: list[str],
    employee_min: int,
    employee_max: int,
) -> tuple[list[CompanyCandidate], int]:
    """Deterministic post-merge filter for country, <=1000 employees, company type, and website."""
    capped_max = cap_employee_max(employee_max)
    passed: list[CompanyCandidate] = []
    dropped = 0
    for c in candidates:
        if not is_matching_country(c.country, target_countries):
            dropped += 1
            continue
        if not is_within_employee_range(c.employee_count, employee_min, capped_max):
            dropped += 1
            continue
        if not is_within_founded_age_range(c.founded_year):
            dropped += 1
            continue
        if c.company_description and parse_exa_profile(c.company_description).get("is_public"):
            dropped += 1
            continue
        if check_excluded_company_type(
            company_name=c.company_name,
            industry=c.industry,
            description=c.company_description,
            domain=c.domain,
        ):
            dropped += 1
            continue
        if c.company_type and check_excluded_company_type(c.company_type):
            dropped += 1
            continue
        if not has_candidate_company_website(c.website):
            dropped += 1
            continue
        passed.append(c)
    return passed, dropped


def balance_by_country(
    candidates: list[CompanyCandidate],
    target_countries: list[str],
    target_count: int,
) -> tuple[list[CompanyCandidate], list[CompanyCandidate]]:
    """
    Pick up to `target_count` companies in round-robin order across `target_countries`
    so one country doesn't crowd out the others. Remaining leads become `excess`.
    """
    if len(candidates) <= target_count:
        return candidates, []

    buckets: dict[str, list[CompanyCandidate]] = {}
    for c in candidates:
        iso = country_to_iso2(c.country or "") or "OTHER"
        buckets.setdefault(iso, []).append(c)

    order = [code for country in target_countries if (code := country_to_iso2(country))]
    for key in buckets:
        if key not in order:
            order.append(key)

    selected: list[CompanyCandidate] = []
    while len(selected) < target_count:
        added_this_pass = False
        for key in order:
            bucket = buckets.get(key)
            if bucket and len(selected) < target_count:
                selected.append(bucket.pop(0))
                added_this_pass = True
        if not added_this_pass:
            break

    excess: list[CompanyCandidate] = []
    for key in order:
        excess.extend(buckets.get(key, []))
    return selected, excess


def _format_reasons(reason_counts: dict[str, int]) -> str:
    if not reason_counts:
        return "none"
    return ", ".join(f"{k}={v}" for k, v in sorted(reason_counts.items()))


async def run_round_based_search(
    batch: SourceQueryBatch,
    target_count: int,
    target_countries: list[str],
    employee_min: int = 50,
    employee_max: int = 1000,
    existing_domains: set[str] | None = None,
    sources: dict[str, SourceFn] | None = None,
    classifier: ClassifyFn | None = None,
    verify_websites: bool = False,
) -> tuple[list[CompanyCandidate], list[CompanyCandidate]]:
    """
    Execute 1 query per source in parallel per round.
    After dedup + safety checks + Groq classification, trigger the next round
    only if total accepted companies < target_count.
    Returns (selected_companies, excess_companies) so no valid leads are lost.
    """
    active_sources = sources or DEFAULT_SOURCES
    classify_fn = classifier or classify_candidates_batch
    max_rounds = batch.max_rounds()
    if max_rounds == 0 or target_count <= 0:
        return [], []

    source_queries_map = {
        "serper": batch.serper,
        "exa": batch.exa,
        "theirstack": batch.theirstack,
    }

    accepted: list[CompanyCandidate] = []
    seen_domains: set[str] = {d.strip().lower() for d in (existing_domains or set()) if d}
    industry = (
        (batch.serper[0].industry if batch.serper else None)
        or (batch.exa[0].industry if batch.exa else None)
        or (batch.theirstack[0].industry if batch.theirstack else None)
        or ""
    )

    for round_idx in range(max_rounds):
        round_num = round_idx + 1
        tasks = []
        active_names = []

        for name, fn in active_sources.items():
            q_list = source_queries_map.get(name, [])
            if round_idx < len(q_list):
                active_names.append(name)
                tasks.append(fn(q_list[round_idx]))

        if not tasks:
            break

        logger.info("[Round %d/%d] Running 1 query each across: %s", round_num, max_rounds, ", ".join(active_names))
        results = await asyncio.gather(*tasks, return_exceptions=True)

        raw_candidates: list[CompanyCandidate] = []
        for name, result in zip(active_names, results):
            if isinstance(result, Exception):
                logger.warning("[Round %d] [%s] failed: %s", round_num, name, result)
                continue
            raw_candidates.extend(result)

        unique_new, duplicates = _dedupe_round(raw_candidates, seen_domains)
        safety_passed, safety_dropped = _apply_safety_checks(
            unique_new,
            target_countries=target_countries,
            employee_min=employee_min,
            employee_max=cap_employee_max(employee_max),
        )

        # Rule 3: Verify that each candidate's company website actually resolves online.
        if verify_websites and safety_passed:
            reachability = await filter_verified_websites(
                [c.website for c in safety_passed if c.website]
            )
            verified_candidates = [
                c for c in safety_passed if c.website and reachability.get(c.website, False)
            ]
            safety_dropped += len(safety_passed) - len(verified_candidates)
            safety_passed = verified_candidates

        round_accepted, rejected_counts = await classify_fn(
            safety_passed,
            target_industry=industry,
            target_countries=target_countries,
            employee_min=employee_min,
            employee_max=cap_employee_max(employee_max),
        )
        accepted.extend(round_accepted)

        rejected_total = sum(rejected_counts.values())
        source_breakdown: dict[str, int] = {}
        for c in round_accepted:
            src = (c.source or "unknown").strip().lower()
            source_breakdown[src] = source_breakdown.get(src, 0) + 1
        logger.info(
            "[Round %d] Raw: %d | Duplicates skipped: %d | Safety dropped: %d | "
            "Classifier accepted: %d (%s), rejected: %d (%s)",
            round_num,
            len(raw_candidates),
            duplicates,
            safety_dropped,
            len(round_accepted),
            _format_reasons(source_breakdown),
            rejected_total,
            _format_reasons(rejected_counts),
        )

        if len(accepted) >= target_count:
            selected, excess = balance_by_country(accepted, target_countries, target_count)
            logger.info(
                "[Round %d] Target reached: %d / %d companies (%d excess saved). Stopping search.",
                round_num,
                len(selected),
                target_count,
                len(excess),
            )
            return selected, excess

        if round_num < max_rounds:
            logger.info(
                "[Round %d] Progress: %d / %d target companies. Triggering Round %d with next queries...",
                round_num,
                len(accepted),
                target_count,
                round_num + 1,
            )
        else:
            logger.info(
                "[Round %d] All %d query rounds exhausted. Found %d / %d target companies.",
                round_num,
                max_rounds,
                len(accepted),
                target_count,
            )

    return accepted, []
