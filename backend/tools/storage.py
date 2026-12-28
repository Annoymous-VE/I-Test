import csv
import json
import logging
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from schemas.search_results import CompanyCandidate

OUTPUTS_DIR = Path("outputs")
LOGS_DIR = Path("logs")

CSV_COLUMNS = [
    "pipeline_id",
    "date",
    "time",
    "company_name",
    "website",
    "domain",
    "country",
    "city",
    "industry",
    "company_type",
    "founded_year",
    "employee_count",
    "company_description",
    "source_urls",
]


def create_run_metadata() -> tuple[str, str, str]:
    """Return (pipeline_id, date_str, time_str) for the current pipeline run."""
    now = datetime.now()
    return uuid4().hex[:8], now.strftime("%Y-%m-%d"), now.strftime("%H:%M:%S")


def setup_run_logger(pipeline_id: str, logs_dir: Path = LOGS_DIR) -> Path:
    """Configure minimal logging to both terminal and logs/run_<pipeline_id>.log."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / f"run_{pipeline_id}.log"

    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s", datefmt="%H:%M:%S")

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    for handler in list(root_logger.handlers):
        handler.close()
    root_logger.handlers.clear()

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)

    root_logger.addHandler(stream_handler)
    root_logger.addHandler(file_handler)

    # Suppress noisy third-party HTTP request logs; keep our pipeline logs clean.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    return log_path


def load_existing_domains(outputs_dir: Path = OUTPUTS_DIR) -> set[str]:
    """Load previously saved domains from companies.csv and excess_companies.csv."""
    domains: set[str] = set()
    for filename in ("companies.csv", "excess_companies.csv"):
        csv_path = outputs_dir / filename
        if not csv_path.exists() or csv_path.stat().st_size == 0:
            continue
        with csv_path.open("r", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                domain = (row.get("domain") or "").strip().lower()
                if domain:
                    domains.add(domain)
    return domains


def _ensure_csv_header(csv_path: Path) -> None:
    """Safely migrate an older CSV file if its header differs from CSV_COLUMNS."""
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        return
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        existing_header = list(reader.fieldnames or [])
        if existing_header == CSV_COLUMNS:
            return
        rows = list(reader)

    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow({col: row.get(col, "") for col in CSV_COLUMNS})


def _append_candidates_csv(
    csv_path: Path,
    candidates: list[CompanyCandidate],
    pipeline_id: str,
    date_str: str,
    time_str: str,
) -> None:
    """Append CompanyCandidate rows to a CSV file, keeping header aligned with CSV_COLUMNS."""
    _ensure_csv_header(csv_path)
    write_header = not csv_path.exists() or csv_path.stat().st_size == 0
    with csv_path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        if write_header:
            writer.writeheader()
        for c in candidates:
            writer.writerow({
                "pipeline_id": pipeline_id,
                "date": date_str,
                "time": time_str,
                "company_name": c.company_name,
                "website": c.website or "",
                "domain": c.domain or "",
                "country": c.country or "",
                "city": c.city or "",
                "industry": c.industry or "",
                "company_type": c.company_type or "",
                "founded_year": c.founded_year if c.founded_year is not None else "",
                "employee_count": c.employee_count if c.employee_count is not None else "",
                "company_description": c.company_description or "",
                "source_urls": " | ".join(c.source_urls),
            })


def save_excess_outputs(
    excess_candidates: list[CompanyCandidate],
    pipeline_id: str,
    date_str: str,
    time_str: str,
    outputs_dir: Path = OUTPUTS_DIR,
) -> Path:
    """Append valid overflow companies to outputs/excess_companies.csv."""
    outputs_dir.mkdir(parents=True, exist_ok=True)
    excess_path = outputs_dir / "excess_companies.csv"
    if excess_candidates:
        _append_candidates_csv(excess_path, excess_candidates, pipeline_id, date_str, time_str)
    return excess_path


def promote_excess_to_main(
    count: int | None = None,
    outputs_dir: Path = OUTPUTS_DIR,
) -> tuple[int, int]:
    """
    Move `count` rows (or all rows if count is None) from excess_companies.csv
    into companies.csv, skipping duplicates already in companies.csv.
    Returns (moved_count, remaining_excess_count).
    """
    main_path = outputs_dir / "companies.csv"
    excess_path = outputs_dir / "excess_companies.csv"
    if not excess_path.exists() or excess_path.stat().st_size == 0:
        return 0, 0

    with excess_path.open("r", encoding="utf-8") as f:
        excess_rows = list(csv.DictReader(f))
    if not excess_rows:
        return 0, 0

    main_domains: set[str] = set()
    if main_path.exists() and main_path.stat().st_size > 0:
        with main_path.open("r", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                domain = (row.get("domain") or "").strip().lower()
                if domain:
                    main_domains.add(domain)

    to_move: list[dict] = []
    remaining: list[dict] = []
    for row in excess_rows:
        domain = (row.get("domain") or "").strip().lower()
        # Skip duplicates already present in main sheet.
        if domain and domain in main_domains:
            continue
        if count is None or len(to_move) < count:
            to_move.append(row)
            if domain:
                main_domains.add(domain)
        else:
            remaining.append(row)

    if to_move:
        write_header = not main_path.exists() or main_path.stat().st_size == 0
        with main_path.open("a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
            if write_header:
                writer.writeheader()
            writer.writerows(to_move)

    with excess_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(remaining)

    return len(to_move), len(remaining)


def save_run_outputs(
    candidates: list[CompanyCandidate],
    pipeline_id: str,
    date_str: str,
    time_str: str,
    outputs_dir: Path = OUTPUTS_DIR,
) -> tuple[Path, Path]:
    """
    Save current run results to outputs/output.json (overwrite)
    and append all rows to outputs/companies.csv (cumulative).
    """
    outputs_dir.mkdir(parents=True, exist_ok=True)
    json_path = outputs_dir / "output.json"
    csv_path = outputs_dir / "companies.csv"

    # 1. Overwrite output.json with current run only.
    json_payload = {
        "pipeline_id": pipeline_id,
        "date": date_str,
        "time": time_str,
        "total_companies": len(candidates),
        "companies": [c.model_dump() for c in candidates],
    }
    json_path.write_text(json.dumps(json_payload, indent=2), encoding="utf-8")

    # 2. Append to cumulative companies.csv (write header only if new/empty).
    _append_candidates_csv(csv_path, candidates, pipeline_id, date_str, time_str)

    return json_path, csv_path
