import asyncio
import csv
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from industries import DEFAULT_INDUSTRY, get_industry_options
from main import run_contacts_pipeline, run_enrichment_pipeline, run_pipeline
from tools.storage import OUTPUTS_DIR

BASE_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = BASE_DIR.parent / "frontend"

app = FastAPI(title="Lead Discovery UI API")

# Prevents overlapping runs from writing to output.json and root logger simultaneously.
_search_lock = asyncio.Lock()

# Curated high-value B2B buyer markets across tech, marketing, finance, legal, healthcare & back-office.
TARGET_COUNTRIES_CATALOG = [
    {"name": "United States", "code": "US", "region": "North America", "note": "Largest global buyer across all 6 service lines"},
    {"name": "Canada", "code": "CA", "region": "North America", "note": "English-speaking SMB & tech market, high labor costs"},
    {"name": "United Kingdom", "code": "GB", "region": "UK & Europe", "note": "Top European buyer for tech, finance, legal & marketing"},
    {"name": "Ireland", "code": "IE", "region": "UK & Europe", "note": "Major EU hub for SaaS, fintech & healthcare companies"},
    {"name": "Germany", "code": "DE", "region": "UK & Europe", "note": "Largest EU economy; strong engineering & Mittelstand base"},
    {"name": "Netherlands", "code": "NL", "region": "UK & Europe", "note": "High English proficiency, SaaS & logistics hub"},
    {"name": "Switzerland", "code": "CH", "region": "UK & Europe", "note": "Highest EU wages; strong finance & engineering demand"},
    {"name": "Austria", "code": "AT", "region": "UK & Europe", "note": "DACH mid-market manufacturing & software companies"},
    {"name": "Belgium", "code": "BE", "region": "UK & Europe", "note": "B2B services, biotech & corporate HQ market"},
    {"name": "France", "code": "FR", "region": "UK & Europe", "note": "Major European SaaS, creative & engineering market"},
    {"name": "Sweden", "code": "SE", "region": "UK & Europe", "note": "Strong SaaS startup ecosystem & high wage base"},
    {"name": "Denmark", "code": "DK", "region": "UK & Europe", "note": "High-wage tech, green energy & B2B product hub"},
    {"name": "Norway", "code": "NO", "region": "UK & Europe", "note": "High labor costs driving remote engineering demand"},
    {"name": "Australia", "code": "AU", "region": "Asia-Pacific", "note": "Major buyer of remote tech, finance, VA & marketing teams"},
    {"name": "New Zealand", "code": "NZ", "region": "Asia-Pacific", "note": "English-speaking SMB market aligned with Australia"},
    {"name": "Singapore", "code": "SG", "region": "Asia-Pacific", "note": "Premier APAC HQ hub for SaaS, fintech & ops"},
    {"name": "United Arab Emirates", "code": "AE", "region": "Middle East & Tech Hubs", "note": "Fast-growing Dubai/Abu Dhabi B2B, agency & SaaS hub"},
    {"name": "Israel", "code": "IL", "region": "Middle East & Tech Hubs", "note": "Dense B2B SaaS, cyber & R&D product ecosystem"},
]


class SearchRequest(BaseModel):
    """Input fields submitted from the frontend search form."""

    industry: str = Field(default=DEFAULT_INDUSTRY, min_length=1)
    countries: list[str] = Field(default_factory=lambda: ["United States", "Germany", "Australia"])
    target_count: int = Field(default=20, ge=1, le=500)
    employee_min: int = Field(default=50, ge=1)
    employee_max: int = Field(default=1000, ge=1)
    skip_existing: bool = False


class EnrichRequest(BaseModel):
    """Input fields to trigger enrichment & scoring on saved leads."""

    limit: int = Field(default=5, ge=0, le=200)
    batch_size: int = Field(default=5, ge=1, le=10)


class ContactsRequest(BaseModel):
    """Input fields to trigger decision-maker discovery for KEEP leads."""

    limit: int = Field(default=0, ge=0, le=200)
    max_per_company: int = Field(default=2, ge=1, le=5)
    include_phone: bool = False
    skip_existing: bool = True


def _format_label(key: str) -> str:
    """Turn a snake_case industry key into a readable dropdown label."""
    return key.replace("_", " ").title()


@app.get("/api/options")
def get_options() -> dict:
    """Return only the approved target industry options and default form values."""
    return {
        "industries": get_industry_options(),
        "countries": TARGET_COUNTRIES_CATALOG,
        "defaults": {
            "industry": DEFAULT_INDUSTRY,
            "countries": ["United States", "Germany", "Australia"],
            "target_count": 20,
            "employee_min": 50,
            "employee_max": 1000,
            "skip_existing": False,
        },
    }


@app.get("/api/companies")
def get_saved_companies() -> dict:
    """Read all rows currently saved in the cumulative outputs/companies.csv sheet."""
    csv_path = OUTPUTS_DIR / "companies.csv"
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        return {"total": 0, "companies": []}

    with csv_path.open("r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    return {"total": len(rows), "companies": rows}


@app.get("/api/scored-leads")
def get_scored_leads() -> dict:
    """Read all rows currently saved in outputs/scored.csv."""
    csv_path = OUTPUTS_DIR / "scored.csv"
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        return {"total": 0, "leads": []}

    with csv_path.open("r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    return {"total": len(rows), "leads": rows}


@app.get("/api/contacts")
def get_decision_maker_contacts() -> dict:
    """Read all decision-maker rows saved in outputs/contacts.csv."""
    csv_path = OUTPUTS_DIR / "contacts.csv"
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        return {"total": 0, "contacts": []}

    with csv_path.open("r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    return {"total": len(rows), "contacts": rows}


@app.post("/api/contacts")
async def trigger_contacts(payload: ContactsRequest | None = None) -> dict:
    """Discover and enrich decision makers ONLY for KEEP-HIGH and KEEP-MEDIUM leads."""
    if _search_lock.locked():
        raise HTTPException(status_code=409, detail="A pipeline run is already in progress. Please wait.")

    req = payload or ContactsRequest()
    async with _search_lock:
        try:
            return await run_contacts_pipeline(
                limit=req.limit,
                max_per_company=req.max_per_company,
                include_phone=req.include_phone,
                skip_existing=req.skip_existing,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Contacts pipeline failed: {exc}") from exc


@app.post("/api/enrich")
async def trigger_enrichment(payload: EnrichRequest) -> dict:
    """Run enrichment (job + funding + signals) and 7-criterion scoring on saved leads."""
    if _search_lock.locked():
        raise HTTPException(status_code=409, detail="A pipeline run is already in progress. Please wait.")

    async with _search_lock:
        try:
            return await run_enrichment_pipeline(
                limit=payload.limit,
                batch_size=payload.batch_size,
                only_unscored=True,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Enrichment pipeline failed: {exc}") from exc


@app.post("/api/score-only")
async def trigger_score_only(payload: EnrichRequest | None = None) -> dict:
    """Score only the unscored companies left on outputs/companies.csv. No-op if all are scored."""
    if _search_lock.locked():
        raise HTTPException(status_code=409, detail="A pipeline run is already in progress. Please wait.")

    req = payload or EnrichRequest(limit=0, batch_size=5)
    async with _search_lock:
        try:
            return await run_enrichment_pipeline(
                limit=req.limit,
                batch_size=req.batch_size,
                only_unscored=True,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Scoring failed: {exc}") from exc


@app.post("/api/full-pipeline")
async def trigger_full_pipeline(payload: SearchRequest) -> dict:
    """Run search pipeline first, then enrich & score any unscored companies on the sheet."""
    countries = [c.strip() for c in payload.countries if c.strip()]
    if not countries:
        raise HTTPException(status_code=400, detail="Please enter at least one country.")
    if payload.employee_min > payload.employee_max:
        raise HTTPException(status_code=400, detail="Min employees cannot be greater than Max employees.")

    if _search_lock.locked():
        raise HTTPException(status_code=409, detail="A pipeline run is already in progress. Please wait.")

    async with _search_lock:
        try:
            search_result = await run_pipeline(
                industry=payload.industry.strip(),
                target_countries=countries,
                target_count=payload.target_count,
                employee_min=payload.employee_min,
                employee_max=payload.employee_max,
                skip_existing=payload.skip_existing,
            )
            enrich_result = await run_enrichment_pipeline(
                limit=0,
                batch_size=5,
                only_unscored=True,
            )
            return {
                **search_result,
                "scoring": {
                    "status": enrich_result.get("status"),
                    "total_scored": enrich_result.get("total_scored", 0),
                    "scored_csv": enrich_result.get("scored_csv"),
                },
            }
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Full pipeline failed: {exc}") from exc


@app.post("/api/search")
async def trigger_search(payload: SearchRequest) -> dict:
    """Run the existing lead discovery pipeline and return the fetched results."""
    countries = [c.strip() for c in payload.countries if c.strip()]
    if not countries:
        raise HTTPException(status_code=400, detail="Please enter at least one country.")
    if payload.employee_min > payload.employee_max:
        raise HTTPException(status_code=400, detail="Min employees cannot be greater than Max employees.")

    if _search_lock.locked():
        raise HTTPException(status_code=409, detail="A search is already running. Please wait for it to finish.")

    async with _search_lock:
        try:
            result = await run_pipeline(
                industry=payload.industry.strip(),
                target_countries=countries,
                target_count=payload.target_count,
                employee_min=payload.employee_min,
                employee_max=payload.employee_max,
                skip_existing=payload.skip_existing,
            )
            return result
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Search pipeline failed: {exc}") from exc


# Serve the static frontend folder if it exists.
if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


@app.get("/")
def serve_frontend():
    """Serve the main frontend HTML page."""
    index_path = FRONTEND_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Frontend index.html not found.")
    return FileResponse(index_path)
