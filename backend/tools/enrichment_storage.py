import csv
import json
import re
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from schemas.enrichment import JobPosting
from schemas.scoring import ScoredLead
from schemas.search_results import CompanyCandidate
from tools.storage import OUTPUTS_DIR

SCORED_CSV_COLUMNS = [
    "company_name",
    "domain",
    "website",
    "country",
    "industry",
    "employee_count",
    "total_score",
    "tier",
    "execution_signal",
    "hiring_intent",
    "industry_fit",
    "remote_readiness",
    "buying_trigger",
    "repost_bonus",
    "enrichment_confidence",
    "jobs_60d_count",
    "jobs_7d_count",
    "reposted_jobs_count",
    "total_raised_display",
    "latest_round_type",
    "latest_round_date",
    "funding_status",
    "linkedin_url",
    "score_summary",
    "decision_makers",
    "decision_maker_emails",
    "decision_maker_phones",
    "decision_maker_linkedins",
]


def normalize_job_title(title: str) -> str:
    """Normalize a job title for cross-source deduplication and history matching."""
    cleaned = re.sub(r"[^a-z0-9\s]", " ", (title or "").lower())
    return " ".join(cleaned.split())


def load_job_history(outputs_dir: Path = OUTPUTS_DIR) -> dict[str, dict[str, dict]]:
    """Load persisted job posting history keyed by domain -> normalized_title."""
    history_path = outputs_dir / "job_history.json"
    if not history_path.exists() or history_path.stat().st_size == 0:
        return {}
    try:
        data = json.loads(history_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def update_job_history(
    domain: str,
    jobs: list[JobPosting],
    history: dict[str, dict[str, dict]],
    today: str | None = None,
) -> None:
    """Update in-memory job history for one company domain."""
    if not domain or not jobs:
        return
    today_str = today or datetime.now().strftime("%Y-%m-%d")
    domain_key = domain.strip().lower()
    bucket = history.setdefault(domain_key, {})

    for job in jobs:
        norm_title = normalize_job_title(job.title)
        if not norm_title:
            continue
        seen_date = job.date_posted[:10] if job.date_posted else today_str
        entry = bucket.get(norm_title)
        if entry is None:
            bucket[norm_title] = {
                "first_seen": seen_date,
                "last_seen": today_str,
                "source": job.source,
            }
        else:
            if seen_date < entry.get("first_seen", seen_date):
                entry["first_seen"] = seen_date
            entry["last_seen"] = today_str


def save_job_history(history: dict[str, dict[str, dict]], outputs_dir: Path = OUTPUTS_DIR) -> Path:
    """Persist job_history.json to outputs directory."""
    outputs_dir.mkdir(parents=True, exist_ok=True)
    history_path = outputs_dir / "job_history.json"
    history_path.write_text(json.dumps(history, indent=2), encoding="utf-8")
    return history_path


def load_scored_domains(outputs_dir: Path = OUTPUTS_DIR) -> set[str]:
    """Load already-scored domains (or lowercase company names) from outputs/scored.csv."""
    csv_path = outputs_dir / "scored.csv"
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        return set()
    scored: set[str] = set()
    with csv_path.open("r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            domain = (row.get("domain") or "").strip().lower()
            name = (row.get("company_name") or "").strip().lower()
            if domain:
                scored.add(domain)
            elif name:
                scored.add(name)
    return scored


def load_companies_from_csv(
    csv_path: Path | None = None,
    limit: int | None = None,
    outputs_dir: Path = OUTPUTS_DIR,
) -> list[CompanyCandidate]:
    """Load unique CompanyCandidate rows from outputs/companies.csv (latest row per domain)."""
    target_path = csv_path or (outputs_dir / "companies.csv")
    if not target_path.exists() or target_path.stat().st_size == 0:
        return []

    by_domain: dict[str, CompanyCandidate] = {}
    with target_path.open("r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            name = (row.get("company_name") or "").strip()
            domain = (row.get("domain") or "").strip().lower()
            if not name:
                continue
            key = domain or name.lower()

            emp_raw = (row.get("employee_count") or "").strip()
            emp_count = int(emp_raw) if emp_raw.isdigit() else None

            founded_raw = (row.get("founded_year") or "").strip()
            founded_year = int(founded_raw) if founded_raw.isdigit() else None

            urls_raw = (row.get("source_urls") or "").strip()
            source_urls = [u.strip() for u in urls_raw.split("|") if u.strip()] if urls_raw else []

            by_domain[key] = CompanyCandidate(
                company_name=name,
                website=(row.get("website") or "").strip() or None,
                domain=domain or None,
                country=(row.get("country") or "").strip() or None,
                city=(row.get("city") or "").strip() or None,
                industry=(row.get("industry") or "").strip() or None,
                company_type=(row.get("company_type") or "").strip() or None,
                founded_year=founded_year,
                employee_count=emp_count,
                company_description=(row.get("company_description") or "").strip() or None,
                source_urls=source_urls,
            )

    candidates = list(by_domain.values())
    if limit is not None and limit > 0:
        return candidates[:limit]
    return candidates


def _scored_lead_to_csv_row(lead: ScoredLead) -> dict:
    c = lead.company
    e = lead.enrichment
    s = lead.score
    jobs_7d = sum(1 for j in e.jobs if j.within_7d)
    reposted_count = sum(1 for j in e.jobs if j.repost)
    summary = " | ".join(
        [
            f"Exec={s.execution_signal.score}/3 ({s.execution_signal.reason})",
            f"Intent={s.hiring_intent.score}/3 ({s.hiring_intent.reason})",
            f"Ind={s.industry_fit.score}/2 ({s.industry_fit.reason})",
            f"Remote={s.remote_readiness.score}/2 ({s.remote_readiness.reason})",
            f"Trigger={s.buying_trigger.score}/3 ({s.buying_trigger.reason})",
            f"Repost={s.repost_bonus.score}/2 ({s.repost_bonus.reason})",
            f"Conf={s.enrichment_confidence.score}/2 ({s.enrichment_confidence.reason})",
        ]
    )
    return {
        "company_name": c.company_name,
        "domain": c.domain or e.domain,
        "website": c.website or "",
        "country": c.country or "",
        "industry": c.industry or "",
        "employee_count": c.employee_count if c.employee_count is not None else "",
        "total_score": s.total_score,
        "tier": s.tier,
        "execution_signal": s.execution_signal.score,
        "hiring_intent": s.hiring_intent.score,
        "industry_fit": s.industry_fit.score,
        "remote_readiness": s.remote_readiness.score,
        "buying_trigger": s.buying_trigger.score,
        "repost_bonus": s.repost_bonus.score,
        "enrichment_confidence": s.enrichment_confidence.score,
        "jobs_60d_count": len(e.jobs),
        "jobs_7d_count": jobs_7d,
        "reposted_jobs_count": reposted_count,
        "total_raised_display": e.funding.total_raised_display or "",
        "latest_round_type": e.funding.latest_round_type or "",
        "latest_round_date": e.funding.latest_round_date or "",
        "funding_status": e.funding.funding_status,
        "linkedin_url": e.signals.linkedin_url or "",
        "score_summary": summary,
    }


def save_scored_outputs(
    scored_leads: list[ScoredLead],
    outputs_dir: Path = OUTPUTS_DIR,
    merge_existing: bool = True,
) -> tuple[Path, Path]:
    """
    Save scored leads sorted by total_score descending to:
    - outputs/scored.csv
    - outputs/enriched_leads.json
    When merge_existing=True, previously scored leads are preserved.
    """
    outputs_dir.mkdir(parents=True, exist_ok=True)
    json_path = outputs_dir / "enriched_leads.json"
    csv_path = outputs_dir / "scored.csv"

    # Merge JSON payloads by domain
    merged_json_by_key: dict[str, dict] = {}
    if merge_existing and json_path.exists() and json_path.stat().st_size > 0:
        try:
            old_data = json.loads(json_path.read_text(encoding="utf-8"))
            for item in old_data.get("leads", []):
                key = (
                    (item.get("company") or {}).get("domain")
                    or (item.get("enrichment") or {}).get("domain")
                    or (item.get("company") or {}).get("company_name")
                    or ""
                ).strip().lower()
                if key:
                    merged_json_by_key[key] = item
        except Exception:
            pass

    for lead in scored_leads:
        key = (lead.company.domain or lead.enrichment.domain or lead.company.company_name).strip().lower()
        if key:
            merged_json_by_key[key] = lead.model_dump()

    sorted_json_leads = sorted(
        merged_json_by_key.values(),
        key=lambda item: int((item.get("score") or {}).get("total_score", 0)),
        reverse=True,
    )
    json_path.write_text(
        json.dumps({"total_leads": len(sorted_json_leads), "leads": sorted_json_leads}, indent=2),
        encoding="utf-8",
    )

    # Merge CSV rows by domain
    merged_csv_by_key: dict[str, dict] = {}
    if merge_existing and csv_path.exists() and csv_path.stat().st_size > 0:
        with csv_path.open("r", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                key = ((row.get("domain") or row.get("company_name") or "").strip().lower())
                if key:
                    merged_csv_by_key[key] = row

    for lead in scored_leads:
        row = _scored_lead_to_csv_row(lead)
        key = ((row.get("domain") or row.get("company_name") or "").strip().lower())
        if key:
            # Preserve previously merged decision-maker contact columns on re-score.
            old_row = merged_csv_by_key.get(key, {})
            for col in (
                "decision_makers",
                "decision_maker_emails",
                "decision_maker_phones",
                "decision_maker_linkedins",
            ):
                row[col] = old_row.get(col, "")
            merged_csv_by_key[key] = row

    sorted_csv_rows = sorted(
        merged_csv_by_key.values(),
        key=lambda r: int(r.get("total_score") or 0),
        reverse=True,
    )
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=SCORED_CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(
            [{col: r.get(col, "") for col in SCORED_CSV_COLUMNS} for r in sorted_csv_rows]
        )

    # Also write a clean, color-coded Excel workbook alongside scored.csv.
    export_scored_xlsx(csv_path, outputs_dir / "scored.xlsx")

    return csv_path, json_path


# Eye-friendly color palette for Step 6 Decision/Priority tiers.
_TIER_STYLES: dict[str, tuple[str, str, str]] = {
    # tier_key: (badge_fill, badge_font, subtle_row_fill)
    "high": ("BBF7D0", "14532D", "F0FDF4"),       # Soft green (KEEP - HIGH)
    "medium": ("DCFCE7", "166534", "F7FEF9"),     # Light green (KEEP - MEDIUM)
    "watchlist": ("F4CF65", "6B4E00", "FFFBEB"),  # Soft deep yellow (WATCHLIST)
    "reject": ("FECACA", "991B1B", "FEF2F2"),     # Soft red (REJECT)
}

_TIER_LABELS: dict[str, str] = {
    "high": "KEEP - HIGH",
    "medium": "KEEP - MEDIUM",
    "watchlist": "WATCHLIST",
    "reject": "REJECT",
}

_CENTER_COLUMNS = {
    "country",
    "employee_count",
    "total_score",
    "tier",
    "execution_signal",
    "hiring_intent",
    "industry_fit",
    "remote_readiness",
    "buying_trigger",
    "repost_bonus",
    "enrichment_confidence",
    "jobs_60d_count",
    "jobs_7d_count",
    "reposted_jobs_count",
    "total_raised_display",
    "latest_round_date",
    "funding_status",
}

_COLUMN_WIDTHS: dict[str, int] = {
    "company_name": 24,
    "domain": 24,
    "website": 28,
    "country": 16,
    "industry": 28,
    "employee_count": 15,
    "total_score": 13,
    "tier": 17,
    "execution_signal": 16,
    "hiring_intent": 14,
    "industry_fit": 13,
    "remote_readiness": 17,
    "buying_trigger": 15,
    "repost_bonus": 14,
    "enrichment_confidence": 21,
    "jobs_60d_count": 15,
    "jobs_7d_count": 14,
    "reposted_jobs_count": 19,
    "total_raised_display": 18,
    "latest_round_type": 22,
    "latest_round_date": 18,
    "funding_status": 15,
    "linkedin_url": 34,
    "score_summary": 62,
    "decision_makers": 42,
    "decision_maker_emails": 36,
    "decision_maker_phones": 22,
    "decision_maker_linkedins": 42,
}


def export_scored_xlsx(csv_path: Path, xlsx_path: Path) -> Path:
    """Create a clean, formatted, color-coded Excel workbook from scored.csv."""
    with csv_path.open("r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    wb = Workbook()
    ws = wb.active
    ws.title = "Scored Leads"
    ws.views.sheetView[0].showGridLines = True

    thin_side = Side(style="thin", color="D1D5DB")
    border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    header_fill = PatternFill(start_color="FFE57F", end_color="FFE57F", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="1F2937")
    header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)

    # Header row
    ws.row_dimensions[1].height = 30
    for col_idx, col_name in enumerate(SCORED_CSV_COLUMNS, start=1):
        cell = ws.cell(row=1, column=col_idx, value=col_name)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = header_align
        cell.border = border

    # Data rows
    for row_idx, row_data in enumerate(rows, start=2):
        tier_key = (row_data.get("tier") or "reject").strip().lower()
        badge_hex, font_hex, row_hex = _TIER_STYLES.get(tier_key, _TIER_STYLES["reject"])

        row_fill = PatternFill(start_color=row_hex, end_color=row_hex, fill_type="solid")
        badge_fill = PatternFill(start_color=badge_hex, end_color=badge_hex, fill_type="solid")
        body_font = Font(name="Calibri", size=10, color="1F2937")
        badge_font = Font(name="Calibri", size=10, bold=True, color=font_hex)

        ws.row_dimensions[row_idx].height = 28

        for col_idx, col_name in enumerate(SCORED_CSV_COLUMNS, start=1):
            raw_val = row_data.get(col_name, "")
            # Store numeric columns as real numbers for clean sorting/filtering in Excel.
            if raw_val != "" and col_name in {
                "employee_count",
                "total_score",
                "execution_signal",
                "hiring_intent",
                "industry_fit",
                "remote_readiness",
                "buying_trigger",
                "repost_bonus",
                "enrichment_confidence",
                "jobs_60d_count",
                "jobs_7d_count",
                "reposted_jobs_count",
            }:
                try:
                    value = int(raw_val)
                except ValueError:
                    value = raw_val
            elif col_name == "tier":
                value = _TIER_LABELS.get(tier_key, raw_val.upper())
            else:
                value = raw_val

            cell = ws.cell(row=row_idx, column=col_idx, value=value)
            cell.border = border

            if col_name == "tier":
                cell.fill = badge_fill
                cell.font = badge_font
                cell.alignment = Alignment(horizontal="center", vertical="center")
            else:
                cell.fill = row_fill
                cell.font = Font(name="Calibri", size=10, bold=(col_name == "total_score"), color="1F2937")
                horiz = "center" if col_name in _CENTER_COLUMNS else "left"
                cell.alignment = Alignment(
                    horizontal=horiz,
                    vertical="center",
                    wrap_text=(
                        col_name
                        in {
                            "score_summary",
                            "decision_makers",
                            "decision_maker_emails",
                            "decision_maker_phones",
                            "decision_maker_linkedins",
                        }
                    ),
                )

    # Set clean column widths so nothing is cramped or shows #######.
    for col_idx, col_name in enumerate(SCORED_CSV_COLUMNS, start=1):
        letter = get_column_letter(col_idx)
        ws.column_dimensions[letter].width = _COLUMN_WIDTHS.get(col_name, 16)

    # Freeze header row and add AutoFilter for quick sorting/filtering.
    ws.freeze_panes = "A2"
    last_col_letter = get_column_letter(len(SCORED_CSV_COLUMNS))
    ws.auto_filter.ref = f"A1:{last_col_letter}{max(len(rows) + 1, 1)}"

    wb.save(xlsx_path)
    return xlsx_path


def merge_contacts_into_scored(outputs_dir: Path = OUTPUTS_DIR) -> int:
    """
    Merge decision-maker contacts from outputs/contacts.json into outputs/scored.csv
    and regenerate the styled outputs/scored.xlsx workbook.
    Returns the number of scored rows updated with contact details.
    """
    scored_csv = outputs_dir / "scored.csv"
    contacts_json = outputs_dir / "contacts.json"
    if not scored_csv.exists() or scored_csv.stat().st_size == 0:
        return 0

    contacts_by_domain: dict[str, dict] = {}
    if contacts_json.exists() and contacts_json.stat().st_size > 0:
        try:
            data = json.loads(contacts_json.read_text(encoding="utf-8"))
            for item in data.get("leads", []):
                key = (item.get("domain") or "").strip().lower()
                if key:
                    contacts_by_domain[key] = item
        except Exception:
            pass

    with scored_csv.open("r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    updated = 0
    for row in rows:
        domain = (row.get("domain") or "").strip().lower()
        info = contacts_by_domain.get(domain)
        if info:
            dms = info.get("decision_makers") or []
            row["decision_makers"] = "; ".join(
                f"{d.get('full_name', '')} ({d.get('title', '')})" if d.get("title") else d.get("full_name", "")
                for d in dms
                if d.get("full_name")
            )
            row["decision_maker_emails"] = "; ".join(
                d["email"] for d in dms if d.get("email")
            )
            row["decision_maker_phones"] = "; ".join(
                d["phone"] for d in dms if d.get("phone")
            )
            row["decision_maker_linkedins"] = "; ".join(
                d["linkedin_url"] for d in dms if d.get("linkedin_url")
            )
            if dms:
                updated += 1
        else:
            for col in (
                "decision_makers",
                "decision_maker_emails",
                "decision_maker_phones",
                "decision_maker_linkedins",
            ):
                row.setdefault(col, "")

    with scored_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=SCORED_CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(
            [{col: r.get(col, "") for col in SCORED_CSV_COLUMNS} for r in rows]
        )

    export_scored_xlsx(scored_csv, outputs_dir / "scored.xlsx")
    return updated
