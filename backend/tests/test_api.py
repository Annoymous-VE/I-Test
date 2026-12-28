import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import api


class TestApiAndFrontend(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(api.app)

    def test_frontend_and_static_assets_served(self):
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("Lead Discovery Search", res.text)
        self.assertIn("Start Search", res.text)
        self.assertIn("Run Only Scoring", res.text)
        self.assertIn("Run Full Pipeline", res.text)
        self.assertIn("/static/app.js", res.text)

        js_res = self.client.get("/static/app.js")
        self.assertEqual(js_res.status_code, 200)

        css_res = self.client.get("/static/style.css")
        self.assertEqual(css_res.status_code, 200)

    def test_options_returns_industries_and_defaults(self):
        from tools.query_generator import FALLBACK_CITIES
        from tools.utils import country_to_iso2

        res = self.client.get("/api/options")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        keys = [item["key"] for item in data["industries"]]
        self.assertEqual(keys, ["saas_tech", "ecommerce", "healthtech", "fintech", "legaltech"])
        self.assertEqual(data["defaults"]["industry"], "saas_tech")
        self.assertEqual(data["defaults"]["target_count"], 20)

        countries = data["countries"]
        self.assertGreaterEqual(len(countries), 15)
        for item in countries:
            iso = country_to_iso2(item["name"])
            self.assertEqual(iso, item["code"])
            self.assertIn(iso, FALLBACK_CITIES)

    def test_companies_reads_existing_csv_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            outputs_dir = Path(tmp)
            csv_path = outputs_dir / "companies.csv"
            with csv_path.open("w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=["pipeline_id", "company_name", "website", "domain"])
                writer.writeheader()
                writer.writerow({
                    "pipeline_id": "abc123",
                    "company_name": "Acme Labs",
                    "website": "https://acme.io",
                    "domain": "acme.io",
                })

            with patch.object(api, "OUTPUTS_DIR", outputs_dir):
                res = self.client.get("/api/companies")

            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertEqual(data["total"], 1)
            self.assertEqual(data["companies"][0]["company_name"], "Acme Labs")

    def test_search_validation_rejects_bad_inputs(self):
        res_empty = self.client.post("/api/search", json={"industry": "tech_engineering", "countries": ["  "]})
        self.assertEqual(res_empty.status_code, 400)

        res_range = self.client.post(
            "/api/search",
            json={"industry": "tech_engineering", "countries": ["US"], "employee_min": 500, "employee_max": 100},
        )
        self.assertEqual(res_range.status_code, 400)

    def test_search_triggers_pipeline_and_returns_results(self):
        fake_result = {
            "pipeline_id": "run999",
            "date": "2026-12-22",
            "time": "17:50:00",
            "total_companies": 1,
            "excess_count": 0,
            "companies": [{"company_name": "Beta Corp", "website": "https://beta.io", "domain": "beta.io"}],
            "json_path": "outputs/output.json",
            "csv_path": "outputs/companies.csv",
            "excess_path": None,
            "log_path": "logs/run_run999.log",
        }

        mock_run = AsyncMock(return_value=fake_result)
        with patch.object(api, "run_pipeline", mock_run):
            res = self.client.post(
                "/api/search",
                json={
                    "industry": "marketing_creative",
                    "countries": ["United States", "Germany"],
                    "target_count": 5,
                    "employee_min": 20,
                    "employee_max": 200,
                    "skip_existing": True,
                },
            )

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["pipeline_id"], "run999")
        mock_run.assert_awaited_once_with(
            industry="marketing_creative",
            target_countries=["United States", "Germany"],
            target_count=5,
            employee_min=20,
            employee_max=200,
            skip_existing=True,
        )

    def test_score_only_noop_when_all_companies_already_scored(self):
        import main as main_mod
        from tools import enrichment_storage

        with tempfile.TemporaryDirectory() as tmp:
            outputs_dir = Path(tmp)
            with (outputs_dir / "companies.csv").open("w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=["company_name", "domain"])
                writer.writeheader()
                writer.writerow({"company_name": "Acme Labs", "domain": "acme.io"})

            with (outputs_dir / "scored.csv").open("w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=["company_name", "domain", "total_score"])
                writer.writeheader()
                writer.writerow({"company_name": "Acme Labs", "domain": "acme.io", "total_score": "11"})

            mock_enrich = AsyncMock()
            with (
                patch.object(enrichment_storage, "OUTPUTS_DIR", outputs_dir),
                patch.object(
                    main_mod,
                    "load_companies_from_csv",
                    lambda limit=None: enrichment_storage.load_companies_from_csv(limit=limit, outputs_dir=outputs_dir),
                ),
                patch.object(
                    main_mod,
                    "load_scored_domains",
                    lambda: enrichment_storage.load_scored_domains(outputs_dir=outputs_dir),
                ),
                patch.object(main_mod, "enrich_and_score_leads", mock_enrich),
            ):
                res = self.client.post("/api/score-only", json={"limit": 0, "batch_size": 5})

            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertEqual(data["status"], "noop")
            self.assertEqual(data["total_scored"], 0)
            self.assertEqual(data["already_scored_count"], 1)
            mock_enrich.assert_not_awaited()

    def test_full_pipeline_runs_search_then_scoring(self):
        fake_search = {
            "pipeline_id": "run111",
            "date": "2026-12-23",
            "time": "12:40:00",
            "total_companies": 2,
            "excess_count": 0,
            "companies": [],
            "json_path": "outputs/output.json",
            "csv_path": "outputs/companies.csv",
            "excess_path": None,
            "log_path": "logs/run_run111.log",
        }
        fake_enrich = {
            "status": "completed",
            "total_scored": 2,
            "scored_csv": "outputs/scored.csv",
        }
        with (
            patch.object(api, "run_pipeline", AsyncMock(return_value=fake_search)) as mock_s,
            patch.object(api, "run_enrichment_pipeline", AsyncMock(return_value=fake_enrich)) as mock_e,
        ):
            res = self.client.post(
                "/api/full-pipeline",
                json={"industry": "saas_tech", "countries": ["United States"], "target_count": 2},
            )

        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["total_companies"], 2)
        self.assertEqual(data["scoring"]["total_scored"], 2)
        mock_s.assert_awaited_once()
        mock_e.assert_awaited_once_with(limit=0, batch_size=5, only_unscored=True)


if __name__ == "__main__":
    unittest.main()
