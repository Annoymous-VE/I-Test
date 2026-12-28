# Project Context Brief (for ChatGPT): Lead Discovery, Enrichment & Scoring Pipeline

> **How to use this document:** This is a complete context brief explaining what we are building, what is already implemented, how the system works end-to-end, our design rules, and where we are today. Use this as your baseline whenever helping us design, debug, optimize, or extend this project.

---

## 1. What We Are Building (Business Goal)

We are building an internal **B2B Lead Discovery, Enrichment, and Scoring System** for a **Virtual Employee (VE) / remote-talent staffing business**.

Instead of scraping random job boards or manually researching companies, the system follows a **company-first approach**:
1. **Find the right companies** (independent, privately held SMB/mid-market companies with 50–1,000 employees, ideally 3–12 years old, in approved B2B markets and industries).
2. **Filter out junk early** (no job boards, staffing/outsourcing agencies, consulting firms, freelancer marketplaces, MNCs, public companies, or subsidiaries).
3. **Enrich each company** with live hiring signals (recent job postings & reposts), funding history, LinkedIn presence, and remote/distributed team cues.
4. **Score each lead (0–17)** against a structured **7-criterion VE buying-intent rubric** and bucket them into `hot`, `warm`, and `low` tiers so the sales team can prioritize outreach.

---

## 2. Current Status (What Is Already Built)

Everything below is **built and working**:

- **Discovery Pipeline**: Multi-source, round-based parallel search across **Serper**, **Exa**, and **TheirStack** using Groq-generated (or static fallback) `(sub-niche × city × country)` market slices.
- **Safety & Eligibility Filtering**: Deterministic rules + a strict **Groq LLM classifier** (`llama-3.3-70b-versatile`) that fails closed so unverified leads never enter the sheet.
- **Country Balancing & Overflow Handling**: Round-robin country balancing so one country doesn't dominate; extra valid leads are saved to `excess_companies.csv` instead of being discarded.
- **Enrichment Pipeline**: Parallel per-company lookups for jobs (TheirStack, career pages, LinkedIn), funding (Apollo, Fundable, Serper/Groq fallback), and company signals (LinkedIn URL & distributed team cues).
- **7-Criterion Scoring Engine**: 1 batched Groq semantic call per company (role VE-deliverability + JD pain language) combined with deterministic scoring rules and cross-run repost detection via `job_history.json`.
- **FastAPI Backend (`backend/api.py`)**: REST API with an `asyncio.Lock` to prevent concurrent runs from colliding on output files/logs.
- **Web Dashboard (`frontend/`)**: Lightweight vanilla HTML/CSS/JS UI to run searches, score-only runs, or the full pipeline, and inspect/filter **Latest Search**, **Saved Sheet**, and **Scored Leads**.
- **Test Suite (`backend/tests/`)**: Unit/integration tests for the API, search pipeline, enrichment tools, and scoring logic.

---

## 3. End-to-End Workflow Diagrams

### 3.1 High-Level Architecture

```mermaid
flowchart LR
    UI["Frontend UI (HTML/CSS/JS)"] --> API["FastAPI Server (backend/api.py)"]
    CLI["CLI (backend/main.py)"] --> DP["Discovery Pipeline"]
    CLI --> EP["Enrichment & Scoring Pipeline"]
    CLI --> PE["Promote Excess Leads"]

    API -->|"POST /api/search"| DP
    API -->|"POST /api/enrich, /api/score-only"| EP
    API -->|"POST /api/full-pipeline"| DP
    DP -->|"Then auto-runs unscored"| EP

    DP --> OUT1["outputs/output.json\noutputs/companies.csv\noutputs/excess_companies.csv"]
    EP --> OUT2["outputs/scored.csv\noutputs/enriched_leads.json\noutputs/job_history.json"]
    OUT1 -->|"GET /api/companies"| API
    OUT2 -->|"GET /api/scored-leads"| API
```

### 3.2 Discovery Pipeline Flow

```mermaid
flowchart TD
    A["Start Discovery Run\n(industry, countries, target_count, size)"] --> B["Create Run Metadata & Logger\n(logs/run_<id>.log)"]
    B --> C{"skip_existing?"}
    C -->|Yes| D["Load existing domains from\ncompanies.csv & excess_companies.csv"]
    C -->|No| E["Empty seen_domains set"]
    D --> F["Generate 3 Shared Market Slices\n(sub_niche × city × country)\nvia Groq (fallback: static)"]
    E --> F

    F --> G["Format SourceQueryBatch (3 rounds × 3 sources)\n• Serper (ATS hosts + exclusions)\n• Exa (natural-language qualifiers)\n• TheirStack (industry IDs + page slicing)"]

    G --> H["Round Loop (Round 1..3)"]
    H --> I["Run 1 query per source in parallel\n(asyncio.gather)"]
    I --> J["Deduplicate within round &\nskip already seen domains"]
    J --> K["Deterministic Safety Checks\n• Target country match\n• Employee range (hard max 1000)\n• Company age (3–12 yrs if known)\n• Not public / excluded type\n• Has valid company website"]
    K --> L["Optional: Website Reachability Check"]
    L --> M["Groq Batch Classifier\n(batch_size=8, temp=0.0, fails closed)"]
    M --> N{"accepted >= target_count?"}
    N -->|Yes| O["Balance by Country (round-robin)\nSplit into selected + excess"]
    N -->|No & rounds left| H
    N -->|No & exhausted| P["Use all accepted companies"]
    O --> Q["Save output.json (overwrite)\nAppend companies.csv & excess_companies.csv"]
    P --> Q
```

### 3.3 Enrichment & 7-Criterion Scoring Flow

```mermaid
flowchart TD
    A["Load Companies from\noutputs/companies.csv"] --> B{"only_unscored?"}
    B -->|Yes| C["Filter out domains already in\noutputs/scored.csv"]
    B -->|No| D["Use loaded list"]
    C --> E{"Any companies left?"}
    D --> E
    E -->|No| F["Return status: noop"]
    E -->|Yes| G["Load job_history.json &\nCreate TheirStack Semaphore (default=2)"]

    G --> H["Batch Loop (default batch_size=5)"]
    H --> I["Per Company in Parallel"]
    I --> J["Job Tool\n(TheirStack / Career Page / LinkedIn)\n+ Repost Detection"]
    I --> K["Funding Tool\n(Apollo / Fundable / Serper+Groq)"]
    J --> L["Company Signals\n(Description + Apollo + Serper LinkedIn fallback)"]
    K --> L

    L --> M["Assemble CompanyEnrichment"]
    M --> N["Single Batched Groq Call\n(SemanticJobAnalysis:\nrole verdicts 0–3 + JD pain flags)"]
    N --> O["Deterministic 7-Criterion Scorer (0–17)\n1. Execution Signal (0–3)\n2. Hiring Intent (0–3)\n3. Industry Fit (0–2)\n4. Remote Readiness (0–2)\n5. Buying Trigger (0–3)\n6. Repost Bonus (0–2)\n7. Enrichment Confidence (0–2)"]
    O --> P["Assign Tier\nhot >= 12 | warm >= 7 | low < 7"]
    P --> Q["Update job_history.json"]
    Q --> R["Merge & Save Sorted (desc)\noutputs/scored.csv & outputs/enriched_leads.json"]
```

---

## 4. Tech Stack & Folder Structure

- **Python**: `>=3.12`, managed with **`uv`** and isolated in **`.venv`**
- **Libraries**: `fastapi`, `uvicorn`, `httpx`, `pydantic`, `python-dotenv`
- **External APIs**: Serper (Google Search), Exa, TheirStack, Apollo (`/organizations/enrich`), Fundable, Tavily (`/extract`), Groq (`llama-3.3-70b-versatile`)
- **Frontend**: Vanilla HTML5, CSS3, JavaScript (no framework/build step)

```text
Test/
├── backend/
│   ├── api.py                         # FastAPI server, REST endpoints & static UI serving
│   ├── main.py                        # CLI & programmatic entrypoints
│   ├── industries.py                  # Approved industries, sub-niches, TheirStack IDs & guidance
│   ├── roles.py                       # VE deliverable service categories & role lists
│   ├── pyproject.toml / uv.lock       # uv dependency config
│   ├── schemas/                       # Pydantic models (queries, results, enrichment, scoring)
│   ├── tools/
│   │   ├── query_generator.py         # Market slices + Serper/Exa/TheirStack query builders
│   │   ├── search_orchestrator.py     # Round-based search, dedup, safety checks, country balance
│   │   ├── search_serper.py           # Serper ATS-scoped search adapter
│   │   ├── search_exa.py              # Exa semantic search adapter
│   │   ├── search_theirstack.py       # TheirStack /v1/companies/search adapter
│   │   ├── eligibility_rules.py       # Hard employee cap, age window, exclusions, website check
│   │   ├── classifier.py              # Batched Groq strict B2B classifier (fails closed)
│   │   ├── storage.py                 # Logging, output.json, companies.csv, excess_companies.csv
│   │   ├── enrichment_orchestrator.py # Parallel batched enrichment & scoring runner
│   │   ├── job_tool.py                # Job collection & repost detection
│   │   ├── funding_tool.py            # Apollo/Fundable/Serper+Groq funding lookup
│   │   ├── company_signals.py         # LinkedIn URL & distributed team cues
│   │   ├── scoring.py                 # Batched Groq semantic analysis + 7-criterion rubric
│   │   ├── enrichment_storage.py      # job_history.json, scored.csv, enriched_leads.json
│   │   └── utils.py                   # Country/ISO2, employee range, Exa profile parser
│   ├── tests/                         # test_api, test_search_pipeline, test_enrichment_tools, test_scoring
│   ├── outputs/                       # CSV/JSON artifacts
│   └── logs/                          # Per-run logs (run_<pipeline_id>.log)
└── frontend/
    ├── index.html
    ├── style.css
    └── app.js
```

---

## 5. Key Rules, Filters & Rubric

### 5.1 Approved Target Industries (`backend/industries.py`)
- **Core**: `saas_tech` (default), `ecommerce`
- **Adjacent**: `healthtech`, `fintech`, `legaltech`
- **Global TheirStack Exclusions**: Staffing & Recruiting (`104`), HR Services (`137`), Outsourcing & Offshoring Consulting (`123`), Business Consulting & Services (`11`).

### 5.2 Hard Eligibility Rules (`backend/tools/eligibility_rules.py`)
- **Hard max employees**: `1000` (clamped automatically)
- **Prime age window**: `3–12` years old (unknown `founded_year` passes)
- **Serper ATS hosts**: `boards.greenhouse.io`, `jobs.lever.co`, `jobs.ashbyhq.com`, `apply.workable.com`
- **Excluded domains**: Job boards, freelancer marketplaces, blogs (`linkedin.com`, `indeed.com`, `upwork.com`, `fiverr.com`, `medium.com`, `substack.com`, etc.)
- **Excluded company patterns**: `consulting_or_staffing`, `freelancer_marketplace`, `job_board`
- **Classifier behavior**: Runs in batches of `8` with `temperature=0.0`; **fails closed** on API errors or omitted domains so bad leads don't sneak through.

### 5.3 7-Criterion Scoring Rubric (`backend/tools/scoring.py`, 0–17 total)

| # | Criterion | Max | Scoring Logic |
| :- | :--- | :-: | :--- |
| 1 | **Execution Signal** | `3` | Best VE-deliverable role match from `roles.py` scored by Groq (`3`=direct VE fit, `2`=close, `1`=borderline, `0`=exec/strategic). |
| 2 | **Hiring Intent** | `3` | Same-role volume + 60d reposts (`3`: ≥3 same + repost ≤60d; `2`: ≥3 same or repost ≤60d; `1`: 2 same or open ≥45d). |
| 3 | **Industry Fit** | `2` | Core SaaS/tech/e-com vs adjacent (fintech/healthtech/legaltech), ideal size (`50–300`), and funding status. |
| 4 | **Remote Readiness** | `2` | Explicit `remote` job + distributed team signal (`2`: both; `1`: remote role only; `0`: neither). |
| 5 | **Buying Trigger** | `3` | Recent funding (`≤12m`/`≤24m`), active execution hiring, repost `≤45d`, open `≥45d`, JD scaling pain flags from Groq. |
| 6 | **Repost Bonus** | `2` | Confirmed repost (`2`), suspected cross-source match (`1`), none (`0`). |
| 7 | **Enrichment Confidence** | `2` | Checks aligned: Funding, LinkedIn Profile, Jobs/Career (`2`: 3/3; `1`: 2/3; `0`: ≤1/3). |
| | **Total** | **17** | **`hot` ≥ 12** · **`warm` 7–11** · **`low` < 7** |

---

## 6. API Endpoints & Data Outputs

### FastAPI Endpoints (`backend/api.py`)
- `GET /` — Serves `frontend/index.html`
- `GET /api/options` — Approved industries, 18-country catalog, and default form values
- `GET /api/companies` — Reads `outputs/companies.csv`
- `GET /api/scored-leads` — Reads `outputs/scored.csv`
- `POST /api/search` — Runs discovery pipeline
- `POST /api/enrich` — Enriches & scores unscored leads
- `POST /api/score-only` — Same as `/api/enrich` (no-op if all companies are already scored)
- `POST /api/full-pipeline` — Runs discovery, then enriches & scores unscored leads

### Output Files (`backend/outputs/`)
- `output.json` — Latest discovery run only (overwritten)
- `companies.csv` — Cumulative accepted companies
- `excess_companies.csv` — Overflow valid companies (can be moved via `--promote-excess`)
- `job_history.json` — Per-domain normalized job title history for repost detection
- `scored.csv` — Cumulative scored leads, sorted by `total_score` descending
- `enriched_leads.json` — Full nested records (`company`, `enrichment`, `score`), sorted descending

---

## 7. Project Conventions & How to Run

When suggesting code or changes for this project, please follow our rules:
- Use **`uv`** as the package manager and **`.venv`** for isolation.
- Keep folder structure clean and minimal (no over-engineering).
- Write **simple, readable code** with concise comments only where helpful.
- Include simple tests to verify new or changed behavior.

```powershell
# From backend/
uv run uvicorn api:app --reload
uv run python main.py --industry saas_tech --countries "United States" "Germany" "Australia" --target-count 20 --skip-existing
uv run python main.py --enrich --enrich-limit 5 --batch-size 5
uv run python main.py --promote-excess 10
uv run pytest
```
