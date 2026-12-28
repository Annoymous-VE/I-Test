import csv
import json
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from schemas.contacts import LeadContacts
from tools.storage import OUTPUTS_DIR

CONTACTS_CSV_COLUMNS = [
    "company_name",
    "domain",
    "tier",
    "total_score",
    "full_name",
    "title",
    "email",
    "email_status",
    "email_source",
    "phone",
    "phone_type",
    "phone_source",
    "linkedin_url",
    "confidence",
    "notes",
]

_TIER_STYLES: dict[str, tuple[str, str, str]] = {
    "high": ("BBF7D0", "14532D", "F0FDF4"),    # Soft green (KEEP - HIGH)
    "medium": ("DCFCE7", "166534", "F7FEF9"),  # Light green (KEEP - MEDIUM)
}

_TIER_LABELS: dict[str, str] = {
    "high": "KEEP - HIGH",
    "medium": "KEEP - MEDIUM",
}

_COLUMN_WIDTHS: dict[str, int] = {
    "company_name": 22,
    "domain": 22,
    "tier": 16,
    "total_score": 12,
    "full_name": 24,
    "title": 30,
    "email": 30,
    "email_status": 14,
    "email_source": 20,
    "phone": 18,
    "phone_type": 12,
    "phone_source": 20,
    "linkedin_url": 38,
    "confidence": 12,
    "notes": 28,
}

_CENTER_COLUMNS = {"tier", "total_score", "email_status", "phone_type", "confidence"}


def load_keep_leads(outputs_dir: Path = OUTPUTS_DIR) -> list[dict]:
    """Load only KEEP - HIGH and KEEP - MEDIUM leads from outputs/scored.csv."""
    csv_path = outputs_dir / "scored.csv"
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        return []

    keep_rows: list[dict] = []
    with csv_path.open("r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            tier = (row.get("tier") or "").strip().lower()
            if tier in ("high", "medium"):
                keep_rows.append(row)
    return keep_rows


def load_existing_contact_domains(outputs_dir: Path = OUTPUTS_DIR) -> set[str]:
    """Return domains already persisted in outputs/contacts.json so we don't re-spend credits."""
    json_path = outputs_dir / "contacts.json"
    if not json_path.exists() or json_path.stat().st_size == 0:
        return set()
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
        return {
            (item.get("domain") or "").strip().lower()
            for item in data.get("leads", [])
            if item.get("domain")
        }
    except Exception:
        return set()


def export_contacts_xlsx(csv_path: Path, xlsx_path: Path) -> Path:
    """Create a clean, color-coded Excel workbook from contacts.csv."""
    with csv_path.open("r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    wb = Workbook()
    ws = wb.active
    ws.title = "Decision Makers"
    ws.views.sheetView[0].showGridLines = True

    thin_side = Side(style="thin", color="D1D5DB")
    border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    header_fill = PatternFill(start_color="FFE57F", end_color="FFE57F", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="1F2937")
    header_align = Alignment(horizontal="center", vertical="center", wrap_text=True)

    ws.row_dimensions[1].height = 30
    for col_idx, col_name in enumerate(CONTACTS_CSV_COLUMNS, start=1):
        cell = ws.cell(row=1, column=col_idx, value=col_name)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = header_align
        cell.border = border

    for row_idx, row_data in enumerate(rows, start=2):
        tier_key = (row_data.get("tier") or "medium").strip().lower()
        badge_hex, font_hex, row_hex = _TIER_STYLES.get(tier_key, _TIER_STYLES["medium"])

        row_fill = PatternFill(start_color=row_hex, end_color=row_hex, fill_type="solid")
        badge_fill = PatternFill(start_color=badge_hex, end_color=badge_hex, fill_type="solid")
        badge_font = Font(name="Calibri", size=10, bold=True, color=font_hex)

        ws.row_dimensions[row_idx].height = 26
        for col_idx, col_name in enumerate(CONTACTS_CSV_COLUMNS, start=1):
            raw_val = row_data.get(col_name, "")
            if raw_val != "" and col_name in ("total_score", "confidence"):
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
                cell.font = Font(name="Calibri", size=10, bold=(col_name == "full_name"), color="1F2937")
                horiz = "center" if col_name in _CENTER_COLUMNS else "left"
                cell.alignment = Alignment(horizontal=horiz, vertical="center")

    for col_idx, col_name in enumerate(CONTACTS_CSV_COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(col_idx)].width = _COLUMN_WIDTHS.get(col_name, 16)

    ws.freeze_panes = "A2"
    last_col = get_column_letter(len(CONTACTS_CSV_COLUMNS))
    ws.auto_filter.ref = f"A1:{last_col}{max(len(rows) + 1, 1)}"

    wb.save(xlsx_path)
    return xlsx_path


def save_contacts_outputs(
    new_leads: list[LeadContacts],
    outputs_dir: Path = OUTPUTS_DIR,
    merge_existing: bool = True,
) -> tuple[Path, Path, Path]:
    """Persist decision-maker contacts to contacts.json, contacts.csv, and styled contacts.xlsx."""
    outputs_dir.mkdir(parents=True, exist_ok=True)
    json_path = outputs_dir / "contacts.json"
    csv_path = outputs_dir / "contacts.csv"
    xlsx_path = outputs_dir / "contacts.xlsx"

    by_domain: dict[str, dict] = {}
    if merge_existing and json_path.exists() and json_path.stat().st_size > 0:
        try:
            old = json.loads(json_path.read_text(encoding="utf-8"))
            for item in old.get("leads", []):
                key = (item.get("domain") or "").strip().lower()
                if key:
                    by_domain[key] = item
        except Exception:
            pass

    for lead in new_leads:
        key = lead.domain.strip().lower()
        if key:
            by_domain[key] = lead.model_dump()

    sorted_leads = sorted(
        by_domain.values(),
        key=lambda item: int(item.get("total_score", 0)),
        reverse=True,
    )
    json_path.write_text(
        json.dumps({"total_companies": len(sorted_leads), "leads": sorted_leads}, indent=2),
        encoding="utf-8",
    )

    # Flatten one row per decision maker for easy CSV / Excel outreach.
    flat_rows: list[dict] = []
    for item in sorted_leads:
        for dm in item.get("decision_makers", []):
            flat_rows.append(
                {
                    "company_name": item.get("company_name", ""),
                    "domain": item.get("domain", ""),
                    "tier": item.get("tier", "medium"),
                    "total_score": item.get("total_score", 0),
                    "full_name": dm.get("full_name", ""),
                    "title": dm.get("title", ""),
                    "email": dm.get("email") or "",
                    "email_status": dm.get("email_status", "not_found"),
                    "email_source": dm.get("email_source") or "",
                    "phone": dm.get("phone") or "",
                    "phone_type": dm.get("phone_type") or "",
                    "phone_source": dm.get("phone_source") or "",
                    "linkedin_url": dm.get("linkedin_url") or "",
                    "confidence": dm.get("confidence") if dm.get("confidence") is not None else "",
                    "notes": dm.get("notes") or "",
                }
            )

    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CONTACTS_CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(flat_rows)

    export_contacts_xlsx(csv_path, xlsx_path)
    return csv_path, json_path, xlsx_path
