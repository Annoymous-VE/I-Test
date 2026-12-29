import argparse
import asyncio
import logging

from tools.contact_storage import load_existing_contact_domains, load_keep_leads, save_contacts_outputs
from tools.contact_tool import collect_contacts_for_company, fullenrich_find_phones_batch
from tools.enrichment_orchestrator import enrich_and_score_leads
from tools.enrichment_storage import load_companies_from_csv, load_scored_domains, merge_contacts_into_scored
from tools.query_generator import generate_source_queries
from tools.search_orchestrator import run_round_based_search
from tools.storage import (
    create_run_metadata,
    load_existing_domains,
    promote_excess_to_main,
    save_excess_outputs,
    save_run_outputs,
    setup_run_logger,
)

logger = logging.getLogger(__name__)


async def run_pipeline(
    industry: str = "tech_engineering",
    target_countries: list[str] | None = None,
    target_count: int = 20,
    employee_min: int = 50,
    employee_max: int = 1000,
    skip_existing: bool = False,
) -> dict:
    """End-to-end company-first discovery: generate source queries -> round-based search + classify -> save."""
    countries = target_countries or ["United States", "Germany", "Australia"]
    pipeline_id, date_str, time_str = create_run_metadata()
    log_path = setup_run_logger(pipeline_id)

    logger.info(
        "Pipeline started | id=%s | industry=%s | countries=%s | target=%d | size=%d-%d",
        pipeline_id,
        industry,
        countries,
        target_count,
        employee_min,
        employee_max,
    )

    existing_domains = load_existing_domains() if skip_existing else set()
    if skip_existing:
        logger.info("Skipping %d previously saved domains", len(existing_domains))

    # Generate the fixed batch of 3 tailored queries per source from shared (sub-niche x city) slices.
    batch = await generate_source_queries(
        industry=industry,
        target_countries=countries,
        employee_min=employee_min,
        employee_max=employee_max,
    )
    logger.info(
        "Generated queries | serper=%d | exa=%d | theirstack=%d",
        len(batch.serper),
        len(batch.exa),
        len(batch.theirstack),
    )

    selected, excess = await run_round_based_search(
        batch=batch,
        target_count=target_count,
        target_countries=countries,
        employee_min=employee_min,
        employee_max=employee_max,
        existing_domains=existing_domains,
    )
    logger.info("Final accepted companies: %d / %d target (excess: %d)", len(selected), target_count, len(excess))

    json_path, csv_path = save_run_outputs(selected, pipeline_id, date_str, time_str)
    excess_path = None
    if excess:
        excess_path = save_excess_outputs(excess, pipeline_id, date_str, time_str)
        logger.info("Saved %d excess companies -> %s", len(excess), excess_path)
    logger.info("Saved run JSON -> %s | cumulative sheet -> %s | log -> %s", json_path, csv_path, log_path)

    return {
        "pipeline_id": pipeline_id,
        "date": date_str,
        "time": time_str,
        "total_companies": len(selected),
        "excess_count": len(excess),
        "companies": [c.model_dump() for c in selected],
        "json_path": str(json_path),
        "csv_path": str(csv_path),
        "excess_path": str(excess_path) if excess_path else None,
        "log_path": str(log_path),
    }


async def run_enrichment_pipeline(
    limit: int = 0,
    batch_size: int = 5,
    only_unscored: bool = True,
) -> dict:
    """Enrich and score saved leads from outputs/companies.csv into outputs/scored.csv."""
    companies = load_companies_from_csv(limit=None)
    already_scored_count = 0

    if only_unscored:
        scored_domains = load_scored_domains()
        unscored = [
            c
            for c in companies
            if ((c.domain or c.company_name).strip().lower() not in scored_domains)
        ]
        already_scored_count = len(companies) - len(unscored)
        companies = unscored

    if limit > 0:
        companies = companies[:limit]

    if not companies:
        return {
            "status": "noop",
            "message": "All companies on the sheet are already scored. Nothing to run.",
            "total_scored": 0,
            "already_scored_count": already_scored_count,
            "scored_csv": "outputs/scored.csv",
            "enriched_json": "outputs/enriched_leads.json",
            "leads": [],
        }

    pipeline_id, date_str, time_str = create_run_metadata()
    log_path = setup_run_logger(pipeline_id)
    logger.info(
        "Enrichment started | id=%s | leads=%d | skipped_already_scored=%d | batch_size=%d",
        pipeline_id,
        len(companies),
        already_scored_count,
        batch_size,
    )

    scored = await enrich_and_score_leads(companies, batch_size=batch_size, save_outputs=True)
    return {
        "status": "completed",
        "pipeline_id": pipeline_id,
        "date": date_str,
        "time": time_str,
        "total_scored": len(scored),
        "already_scored_count": already_scored_count,
        "scored_csv": "outputs/scored.csv",
        "enriched_json": "outputs/enriched_leads.json",
        "log_path": str(log_path),
        "leads": [s.model_dump() for s in scored],
    }


async def run_contacts_pipeline(
    limit: int = 0,
    max_per_company: int = 2,
    include_phone: bool = True,
    skip_existing: bool = True,
) -> dict:
    """Discover and enrich decision makers ONLY for KEEP - HIGH and KEEP - MEDIUM leads."""
    keep_rows = load_keep_leads()
    existing = load_existing_contact_domains() if skip_existing else set()
    skipped_count = 0

    targets: list[dict] = []
    for row in keep_rows:
        domain = (row.get("domain") or "").strip().lower()
        if skip_existing and domain in existing:
            skipped_count += 1
            continue
        targets.append(row)

    if limit > 0:
        targets = targets[:limit]

    if not targets:
        return {
            "status": "noop",
            "message": "No new KEEP-HIGH / KEEP-MEDIUM leads to enrich with decision makers.",
            "total_companies": 0,
            "total_contacts": 0,
            "skipped_existing": skipped_count,
            "contacts_csv": "outputs/contacts.csv",
            "contacts_xlsx": "outputs/contacts.xlsx",
            "contacts_json": "outputs/contacts.json",
            "leads": [],
        }

    pipeline_id, date_str, time_str = create_run_metadata()
    log_path = setup_run_logger(pipeline_id)
    logger.info(
        "Contacts pipeline started | id=%s | keep_companies=%d | max_per_company=%d | include_phone=%s",
        pipeline_id,
        len(targets),
        max_per_company,
        include_phone,
    )

    results = []
    for row in targets:
        company_name = (row.get("company_name") or "").strip()
        domain = (row.get("domain") or "").strip().lower()
        tier = (row.get("tier") or "medium").strip().lower()
        total_score = int(row.get("total_score") or 0)
        lead_contacts = await collect_contacts_for_company(
            company_name=company_name,
            domain=domain,
            tier=tier,
            total_score=total_score,
            max_per_company=max_per_company,
            # Phone lookup runs once as a single FullEnrich batch after discovery.
            include_phone=False,
        )
        results.append(lead_contacts)
        logger.info(
            "Contacts collected | %s (%s) | people=%d | emails=%d | errors=%s",
            company_name,
            tier,
            len(lead_contacts.decision_makers),
            sum(1 for dm in lead_contacts.decision_makers if dm.email),
            lead_contacts.errors or "none",
        )

    phones_found = 0
    if include_phone and results:
        phones_found = await fullenrich_find_phones_batch(results)
        logger.info("FullEnrich phone enrichment completed | phones_found=%d", phones_found)

    csv_path, json_path, xlsx_path = save_contacts_outputs(results)
    updated_scored = merge_contacts_into_scored()
    total_contacts = sum(len(r.decision_makers) for r in results)
    logger.info(
        "Saved %d decision makers (%d phones) across %d companies -> %s | %s (updated %d rows in scored.csv / scored.xlsx)",
        total_contacts,
        phones_found,
        len(results),
        csv_path,
        xlsx_path,
        updated_scored,
    )

    return {
        "status": "completed",
        "pipeline_id": pipeline_id,
        "date": date_str,
        "time": time_str,
        "total_companies": len(results),
        "total_contacts": total_contacts,
        "total_phones": phones_found,
        "updated_scored_rows": updated_scored,
        "skipped_existing": skipped_count,
        "contacts_csv": str(csv_path),
        "contacts_xlsx": str(xlsx_path),
        "contacts_json": str(json_path),
        "scored_csv": "outputs/scored.csv",
        "scored_xlsx": "outputs/scored.xlsx",
        "log_path": str(log_path),
        "leads": [r.model_dump() for r in results],
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Company-first multi-source lead discovery pipeline")
    parser.add_argument("--industry", default="tech_engineering", help="Industry name or key from roles.py")
    parser.add_argument("--countries", nargs="+", default=["United States", "Germany", "Australia"])
    parser.add_argument("--target-count", type=int, default=20, help="Number of accepted companies to find")
    parser.add_argument("--employee-min", type=int, default=50)
    parser.add_argument("--employee-max", type=int, default=1000)
    parser.add_argument("--skip-existing", action="store_true", help="Skip domains already in outputs/companies.csv or excess_companies.csv")
    parser.add_argument(
        "--promote-excess",
        nargs="?",
        const=0,
        type=int,
        default=None,
        help="Move N leads (or all if omitted) from outputs/excess_companies.csv into outputs/companies.csv",
    )
    parser.add_argument("--enrich", action="store_true", help="Enrich and score saved leads into outputs/scored.csv")
    parser.add_argument("--enrich-limit", type=int, default=5, help="Max saved leads to enrich (0 for all)")
    parser.add_argument("--batch-size", type=int, default=5, help="Number of leads processed per parallel batch")
    parser.add_argument("--contacts", action="store_true", help="Find decision makers for KEEP-HIGH and KEEP-MEDIUM leads")
    parser.add_argument("--contacts-limit", type=int, default=0, help="Max KEEP companies to enrich (0 for all)")
    parser.add_argument("--max-per-company", type=int, default=2, help="Max decision makers per KEEP company")
    parser.add_argument("--no-phone", action="store_true", help="Skip FullEnrich phone enrichment during --contacts")
    parser.add_argument("--include-phone", action="store_true", help="Deprecated no-op; phone enrichment is now enabled by default")
    parser.add_argument("--refresh-contacts", action="store_true", help="Re-run even for domains already in contacts.json")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    if args.promote_excess is not None:
        count = None if args.promote_excess <= 0 else args.promote_excess
        moved, remaining = promote_excess_to_main(count=count)
        print(f"Promoted {moved} excess companies to outputs/companies.csv ({remaining} remaining in excess_companies.csv).")
    elif args.contacts:
        asyncio.run(
            run_contacts_pipeline(
                limit=args.contacts_limit,
                max_per_company=args.max_per_company,
                include_phone=not args.no_phone,
                skip_existing=not args.refresh_contacts,
            )
        )
    elif args.enrich:
        asyncio.run(run_enrichment_pipeline(limit=args.enrich_limit, batch_size=args.batch_size))
    else:
        asyncio.run(
            run_pipeline(
                industry=args.industry,
                target_countries=args.countries,
                target_count=args.target_count,
                employee_min=args.employee_min,
                employee_max=args.employee_max,
                skip_existing=args.skip_existing,
            )
        )
