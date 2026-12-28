import asyncio
import csv
import json
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from schemas.search_queries import SourceQuery, SourceQueryBatch
from schemas.search_results import CompanyCandidate
from tools.classifier import _extract_crucial_excerpt, classify_candidates_batch
from tools.eligibility_rules import (
    HARD_MAX_EMPLOYEES,
    cap_employee_max,
    check_excluded_company_type,
    has_candidate_company_website,
    is_within_founded_age_range,
)
from tools.query_generator import generate_source_queries
from tools.search_exa import ExaSearchClient
from tools.search_orchestrator import balance_by_country, run_round_based_search
from tools.search_serper import SerperSearchClient
from tools.search_theirstack import TheirStackSearchClient
from tools.storage import (
    CSV_COLUMNS,
    load_existing_domains,
    promote_excess_to_main,
    save_excess_outputs,
    save_run_outputs,
    setup_run_logger,
)
from tools.utils import extract_domain, is_matching_country, is_redirect_url, is_within_employee_range, parse_exa_profile


def _sample_batch() -> SourceQueryBatch:
    with patch.dict("os.environ", {"GROQ_API_KEY": ""}, clear=False):
        return asyncio.run(
            generate_source_queries(
                industry="tech_engineering",
                target_countries=["United States", "Germany"],
                employee_min=50,
                employee_max=500,
            )
        )


def _mock_async_client(response: MagicMock) -> MagicMock:
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.post = AsyncMock(return_value=response)
    return client


class TestRedesignedSearchPipeline(unittest.TestCase):
    def test_source_specific_query_generator(self):
        batch = _sample_batch()
        self.assertEqual(len(batch.serper), 3)
        self.assertEqual(len(batch.exa), 3)
        self.assertEqual(len(batch.theirstack), 3)

        # Serper uses ATS hosts; Exa uses natural language (no -exclusions); TheirStack has unique payloads.
        self.assertIn("site:", batch.serper[0].query_text)
        self.assertNotIn("-consulting", batch.exa[0].query_text)
        self.assertIn("with roughly 50 to 500 employees", batch.exa[0].query_text)

        ts_keys = [
            (tuple(q.filters["company_country_code_or"]), q.filters["page"])
            for q in batch.theirstack
        ]
        self.assertEqual(len(ts_keys), len(set(ts_keys)))

    def test_serper_extracts_ats_company_and_strips_redirects(self):
        response = MagicMock()
        response.raise_for_status = MagicMock()
        response.json.return_value = {
            "organic": [
                {
                    "title": "Software Engineer - Acme Labs",
                    "link": "https://boards.greenhouse.io/acme-labs/jobs/12345",
                    "snippet": "Build developer tools in Austin.",
                },
                {
                    "title": "Google Redirect",
                    "link": "https://www.google.com/goto?url=abc",
                    "snippet": "Should be ignored.",
                },
                {
                    "title": "Beta Corp | Careers",
                    "link": "https://www.betacorp.io/careers/senior-dev",
                    "snippet": "B2B SaaS platform.",
                },
            ]
        }
        q = _sample_batch().serper[0]
        with patch("tools.search_serper.httpx.AsyncClient", return_value=_mock_async_client(response)):
            results = asyncio.run(SerperSearchClient(api_key="test-key", max_pages=1).search(q))

        self.assertEqual(len(results), 2)
        self.assertEqual(results[0].company_name, "Acme Labs")
        self.assertEqual(results[0].domain, "boards.greenhouse.io/acme-labs")
        self.assertEqual(results[1].website, "https://betacorp.io")
        self.assertEqual(results[1].domain, "betacorp.io")

    def test_exa_search_passes_clean_payload_without_dropping_missing_regex_fields(self):
        response = MagicMock()
        response.raise_for_status = MagicMock()
        response.json.return_value = {
            "results": [
                {
                    "title": "Acme Robotics - Home",
                    "url": "https://www.acmerobotics.de/about",
                    "highlights": ["Industrial automation product company in Munich."],
                }
            ]
        }
        q = _sample_batch().exa[0]
        mock_client = _mock_async_client(response)
        with patch("tools.search_exa.httpx.AsyncClient", return_value=mock_client):
            results = asyncio.run(ExaSearchClient(api_key="test-key").search(q))

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].domain, "acmerobotics.de")
        self.assertEqual(results[0].website, "https://acmerobotics.de")
        sent_payload = mock_client.post.call_args.kwargs["json"]
        self.assertEqual(sent_payload["category"], "company")
        self.assertEqual(sent_payload["type"], "auto")

    def test_theirstack_uses_companies_endpoint_and_retries_429(self):
        err_response = MagicMock()
        err_response.status_code = 429
        err_response.headers = {"Retry-After": "0"}
        http_429 = httpx.HTTPStatusError("429", request=MagicMock(), response=err_response)

        ok_response = MagicMock()
        ok_response.raise_for_status = MagicMock()
        ok_response.json.return_value = {
            "data": [
                {
                    "name": "Nordic Freight Tech",
                    "domain": "nordicfreight.de",
                    "country_code": "DE",
                    "industry": "Software Development",
                    "employee_count": 140,
                    "short_description": "Logistics SaaS platform.",
                }
            ]
        }

        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(side_effect=[http_429, ok_response])

        q = _sample_batch().theirstack[0]
        with patch("tools.search_theirstack.httpx.AsyncClient", return_value=mock_client):
            with patch("tools.search_theirstack.asyncio.sleep", new_callable=AsyncMock):
                results = asyncio.run(TheirStackSearchClient(api_key="test-key").search(q))

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].domain, "nordicfreight.de")
        self.assertEqual(results[0].employee_count, 140)
        called_url = mock_client.post.call_args_list[0].args[0]
        self.assertTrue(called_url.endswith("/v1/companies/search"))

    def test_utils_deterministic_checks(self):
        self.assertTrue(is_redirect_url("https://www.google.com/goto?url=xyz"))
        self.assertEqual(extract_domain("https://careers.example.io/roles/1"), "example.io")
        self.assertTrue(is_matching_country("Germany", ["US", "DE"]))
        self.assertFalse(is_matching_country("India", ["US", "DE"]))
        self.assertEqual(is_within_employee_range(None, 50, 500), True)
        self.assertFalse(is_within_employee_range(3000, 50, 500))

    def test_excerpt_and_profile_catch_buried_public_and_prose_hq(self):
        long_desc = (
            "Acme Tech builds sensors. " * 40
            + "\n- Type: Public company\n"
            + "- Stock Symbols: ACM (NYSE)\n"
            + "- Acquired by: BigGroup (2024)\n"
            + "Headquartered in Raleigh, North Carolina, United States."
        )
        excerpt = _extract_crucial_excerpt(long_desc, max_chars=1200)
        self.assertIn("Type: Public company", excerpt)
        self.assertIn("Stock Symbols: ACM (NYSE)", excerpt)
        self.assertIn("Acquired by: BigGroup", excerpt)

        profile = parse_exa_profile(long_desc)
        self.assertTrue(profile["is_public"])
        self.assertEqual(profile["city"], "Raleigh")
        self.assertEqual(profile["country"], "United States")

    def test_balance_by_country_round_robin(self):
        candidates = [
            CompanyCandidate(company_name="US1", website="https://us1.com", domain="us1.com", country="United States"),
            CompanyCandidate(company_name="US2", website="https://us2.com", domain="us2.com", country="United States"),
            CompanyCandidate(company_name="US3", website="https://us3.com", domain="us3.com", country="United States"),
            CompanyCandidate(company_name="DE1", website="https://de1.de", domain="de1.de", country="Germany"),
            CompanyCandidate(company_name="DE2", website="https://de2.de", domain="de2.de", country="Germany"),
        ]
        selected, excess = balance_by_country(candidates, ["United States", "Germany"], target_count=4)
        self.assertEqual([c.company_name for c in selected], ["US1", "DE1", "US2", "DE2"])
        self.assertEqual([c.company_name for c in excess], ["US3"])

    def test_groq_classifier_batches_and_counts_reasons(self):
        candidates = [
            CompanyCandidate(company_name="Good SaaS", website="https://goodsaas.io", domain="goodsaas.io"),
            CompanyCandidate(company_name="Startup", website="https://startup.jobs", domain="startup.jobs"),
            CompanyCandidate(company_name="Top Blog", website="https://growthlist.co", domain="growthlist.co"),
        ]
        llm_json = {
            "results": [
                {"domain": "goodsaas.io", "status": "passed", "reason": "none", "cleaned_company_name": "Good SaaS Inc"},
                {"domain": "startup.jobs", "status": "failed", "reason": "job_board", "cleaned_company_name": None},
                {"domain": "growthlist.co", "status": "failed", "reason": "blog_or_media", "cleaned_company_name": None},
            ]
        }
        response = MagicMock()
        response.raise_for_status = MagicMock()
        response.json.return_value = {"choices": [{"message": {"content": json.dumps(llm_json)}}]}

        with patch("tools.classifier.httpx.AsyncClient", return_value=_mock_async_client(response)):
            accepted, reasons = asyncio.run(
                classify_candidates_batch(
                    candidates,
                    target_industry="tech_engineering",
                    target_countries=["US"],
                    employee_min=50,
                    employee_max=500,
                    api_key="test-groq-key",
                )
            )

        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0].company_name, "Good SaaS Inc")
        self.assertEqual(reasons, {"job_board": 1, "blog_or_media": 1})

    def test_groq_classifier_retries_429_and_fails_closed(self):
        candidates = [
            CompanyCandidate(company_name="Job Board Co", website="https://jobsboard.io", domain="jobsboard.io"),
        ]
        err_response = MagicMock()
        err_response.status_code = 429
        err_response.headers = {"Retry-After": "0"}
        http_429 = httpx.HTTPStatusError("429", request=MagicMock(), response=err_response)

        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(side_effect=http_429)

        with patch("tools.classifier.httpx.AsyncClient", return_value=mock_client):
            with patch("tools.classifier.asyncio.sleep", new_callable=AsyncMock):
                accepted, reasons = asyncio.run(
                    classify_candidates_batch(
                        candidates,
                        target_industry="tech_engineering",
                        target_countries=["US"],
                        employee_min=50,
                        employee_max=500,
                        api_key="test-groq-key",
                    )
                )

        # After retries are exhausted, fail closed (never leak unverified companies).
        self.assertEqual(accepted, [])
        self.assertEqual(reasons, {"classifier_error": 1})
        self.assertEqual(mock_client.post.call_count, 4)

    def test_orchestrator_triggers_next_round_until_target_met(self):
        batch = _sample_batch()
        calls: list[str] = []

        async def fake_source(q: SourceQuery) -> list[CompanyCandidate]:
            calls.append(q.source)
            domain = f"{q.source}-{calls.count(q.source)}.io"
            return [CompanyCandidate(company_name=domain, website=f"https://{domain}", domain=domain, country="US", employee_count=100)]

        async def fake_classifier(candidates, **_kwargs):
            return candidates, {}

        selected, excess = asyncio.run(
            run_round_based_search(
                batch=batch,
                target_count=4,
                target_countries=["US", "DE"],
                employee_min=50,
                employee_max=500,
                sources={"serper": fake_source, "exa": fake_source, "theirstack": fake_source},
                classifier=fake_classifier,
                verify_websites=False,
            )
        )

        # Round 1 returns 3 (< 4), so Round 2 must run -> 4 selected + 2 excess preserved.
        self.assertEqual(len(selected), 4)
        self.assertEqual(len(excess), 2)
        self.assertEqual(len(calls), 6)

    def test_storage_load_existing_domains_and_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            outputs_dir = tmp_path / "outputs"
            logs_dir = tmp_path / "logs"

            setup_run_logger("test1234", logs_dir=logs_dir)
            c1 = [CompanyCandidate(company_name="One", website="https://one.com", domain="one.com")]
            c2 = [CompanyCandidate(company_name="Two", website="https://two.com", domain="two.com")]

            json_path, csv_path = save_run_outputs(c1, "run1", "2026-12-21", "11:00:00", outputs_dir=outputs_dir)
            save_run_outputs(c2, "run2", "2026-12-21", "11:05:00", outputs_dir=outputs_dir)

            self.assertEqual(load_existing_domains(outputs_dir), {"one.com", "two.com"})
            json_data = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(json_data["pipeline_id"], "run2")

            with csv_path.open("r", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(list(rows[0].keys()), CSV_COLUMNS)
            self.assertEqual(len(rows), 2)

            root_logger = logging.getLogger()
            for handler in list(root_logger.handlers):
                handler.close()
            root_logger.handlers.clear()

    def test_save_and_promote_excess_companies(self):
        with tempfile.TemporaryDirectory() as tmp:
            outputs_dir = Path(tmp) / "outputs"
            main = [CompanyCandidate(company_name="Main", website="https://main.com", domain="main.com")]
            excess = [
                CompanyCandidate(company_name="Extra 1", website="https://extra1.com", domain="extra1.com"),
                CompanyCandidate(company_name="Extra 2", website="https://extra2.com", domain="extra2.com"),
                CompanyCandidate(company_name="Dup", website="https://main.com", domain="main.com"),
            ]

            _, main_csv = save_run_outputs(main, "run1", "2026-12-21", "12:00:00", outputs_dir=outputs_dir)
            excess_csv = save_excess_outputs(excess, "run1", "2026-12-21", "12:00:00", outputs_dir=outputs_dir)

            self.assertTrue(excess_csv.exists())
            self.assertEqual(load_existing_domains(outputs_dir), {"main.com", "extra1.com", "extra2.com"})

            # Promote 1 row -> extra1 moved, extra2 remains, duplicate dropped.
            moved, remaining = promote_excess_to_main(count=1, outputs_dir=outputs_dir)
            self.assertEqual((moved, remaining), (1, 1))

            # Promote all remaining -> extra2 moved, 0 remain.
            moved, remaining = promote_excess_to_main(count=None, outputs_dir=outputs_dir)
            self.assertEqual((moved, remaining), (1, 0))

            with main_csv.open("r", encoding="utf-8") as f:
                domains = [r["domain"] for r in csv.DictReader(f)]
            self.assertEqual(domains, ["main.com", "extra1.com", "extra2.com"])

    def test_default_eligibility_rules_enforced_across_layers(self):
        # Query layer: rules appended per source; Exa stays natural language without -exclusions.
        with patch.dict("os.environ", {"GROQ_API_KEY": ""}, clear=False):
            batch = asyncio.run(
                generate_source_queries(
                    industry="tech_engineering",
                    target_countries=["United States"],
                    employee_min=50,
                    employee_max=5000,
                )
            )
        self.assertIn("-staffing", batch.serper[0].query_text)
        self.assertNotIn("-staffing", batch.exa[0].query_text)
        self.assertIn("excluding staffing", batch.exa[0].query_text)
        self.assertEqual(batch.theirstack[0].employee_max, HARD_MAX_EMPLOYEES)

        # Employee cap layer: strictly capped at 1000.
        self.assertEqual(cap_employee_max(2500), 1000)
        self.assertTrue(is_within_employee_range(1000, 50, 2500))
        self.assertFalse(is_within_employee_range(1001, 50, 2500))

        # Company type layer: blocks staffing/consulting/agency/marketplace/job boards.
        self.assertEqual(check_excluded_company_type("Apex Staffing", domain="apexstaff.com"), "consulting_or_staffing")
        self.assertEqual(check_excluded_company_type("Upwork", domain="upwork.com"), "job_board")
        self.assertEqual(
            check_excluded_company_type("FlexCo", description="A platform that connects freelancers with startups"),
            "freelancer_marketplace",
        )
        self.assertIsNone(check_excluded_company_type("Acme Robotics", description="Industrial automation hardware.", domain="acmerobotics.io"))

        # Website layer: rejects missing or ATS-only URLs.
        self.assertFalse(has_candidate_company_website(None))
        self.assertFalse(has_candidate_company_website("https://boards.greenhouse.io/acme/jobs/123"))
        self.assertTrue(has_candidate_company_website("https://acmerobotics.io"))

        # Founded year & age layer: 3-12 years old pass, outside fails, None passes.
        profile = parse_exa_profile("- Type: Privately Held\n- Founded: 2019\n- Employees: 120")
        self.assertEqual(profile["company_type"], "Privately Held")
        self.assertEqual(profile["founded_year"], 2019)
        self.assertTrue(is_within_founded_age_range(2019, current_year=2026))
        self.assertFalse(is_within_founded_age_range(2025, current_year=2026))
        self.assertFalse(is_within_founded_age_range(2005, current_year=2026))
        self.assertTrue(is_within_founded_age_range(None, current_year=2026))
        self.assertIn("company_type", CSV_COLUMNS)
        self.assertIn("founded_year", CSV_COLUMNS)

    def test_target_industries_theirstack_ids_and_csv_migration(self):
        from industries import THEIRSTACK_EXCLUDED_INDUSTRY_IDS
        from tools.classifier import _build_classifier_prompt

        with patch.dict("os.environ", {"GROQ_API_KEY": ""}, clear=False):
            batch = asyncio.run(
                generate_source_queries(
                    industry="fintech",
                    target_countries=["United States", "Germany"],
                    employee_min=50,
                    employee_max=1000,
                )
            )
        ts_query = batch.theirstack[0]
        self.assertEqual(ts_query.filters["industry_id_or"], [43, 4])
        self.assertEqual(ts_query.filters["industry_id_not"], THEIRSTACK_EXCLUDED_INDUSTRY_IDS)

        payload = TheirStackSearchClient(api_key="test-key")._build_payload(ts_query)
        self.assertEqual(payload["industry_id_or"], [43, 4])
        self.assertEqual(payload["industry_id_not"], THEIRSTACK_EXCLUDED_INDUSTRY_IDS)

        prompt = _build_classifier_prompt(
            [CompanyCandidate(company_name="AcmePay", website="https://acmepay.io", domain="acmepay.io")],
            target_industry="fintech",
            target_countries=["US"],
            employee_min=50,
            employee_max=1000,
        )
        self.assertIn("Accept independent fintech", prompt)

        # Older 12-column CSV should migrate cleanly to 14 columns without shifting data.
        with tempfile.TemporaryDirectory() as tmp:
            outputs_dir = Path(tmp) / "outputs"
            outputs_dir.mkdir(parents=True)
            csv_path = outputs_dir / "companies.csv"
            old_cols = [c for c in CSV_COLUMNS if c not in ("company_type", "founded_year")]
            with csv_path.open("w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=old_cols)
                writer.writeheader()
                writer.writerow({
                    "pipeline_id": "old1",
                    "date": "2026-12-20",
                    "time": "10:00:00",
                    "company_name": "LegacyCo",
                    "website": "https://legacy.io",
                    "domain": "legacy.io",
                    "country": "United States",
                    "city": "Austin",
                    "industry": "Software Development",
                    "employee_count": "120",
                    "company_description": "Old row.",
                    "source_urls": "https://legacy.io",
                })
            save_run_outputs(
                [
                    CompanyCandidate(
                        company_name="NewCo",
                        website="https://new.io",
                        domain="new.io",
                        company_type="Privately held",
                        founded_year=2020,
                        employee_count=90,
                    )
                ],
                "new1",
                "2026-12-23",
                "11:00:00",
                outputs_dir=outputs_dir,
            )
            with csv_path.open("r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                self.assertEqual(reader.fieldnames, CSV_COLUMNS)
                rows = list(reader)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["employee_count"], "120")
            self.assertEqual(rows[0]["company_type"], "")
            self.assertEqual(rows[0]["founded_year"], "")
            self.assertEqual(rows[1]["company_type"], "Privately held")
            self.assertEqual(rows[1]["founded_year"], "2020")
            self.assertEqual(rows[1]["employee_count"], "90")


if __name__ == "__main__":
    unittest.main()
