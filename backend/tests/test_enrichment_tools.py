import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from schemas.enrichment import CompanySignals, FundingInfo, JobPosting
from schemas.scoring import ScoredLead
from schemas.search_results import CompanyCandidate
from tools.company_signals import parse_signals_from_description
from tools.enrichment_orchestrator import enrich_and_score_company
from tools.enrichment_storage import (
    load_companies_from_csv,
    load_job_history,
    save_job_history,
    save_scored_outputs,
    update_job_history,
)
from tools.funding_tool import format_usd_display, parse_amount_usd
from tools.job_tool import deduplicate_and_mark_reposts, parse_employment_type, parse_work_mode
from tools.scoring import compute_lead_score
from schemas.scoring import SemanticJobAnalysis


class TestEnrichmentTools(unittest.TestCase):
    def test_job_parsers_and_deduplication_with_history(self):
        self.assertEqual(parse_employment_type(["Full-time"]), "full_time")
        self.assertEqual(parse_employment_type("Contract"), "contract")
        self.assertEqual(parse_work_mode(remote_flag=True), "remote")
        self.assertEqual(parse_work_mode(text="Hybrid in Berlin"), "hybrid")

        jobs = [
            JobPosting(
                title="Customer Support Specialist",
                description="Short desc",
                date_posted="2026-12-20",
                work_mode="remote",
                repost=False,
                source="career_page",
            ),
            JobPosting(
                title="Customer Support Specialist",
                description="Much longer job description from LinkedIn",
                date_posted="2026-12-18",
                work_mode="unknown",
                repost=True,
                repost_evidence="linkedin_snippet: Reposted 3 days ago",
                source="linkedin",
            ),
            JobPosting(
                title="Full Stack Developer",
                description="Build web apps",
                date_posted="2026-12-15",
                source="theirstack",
            ),
        ]

        history = {
            "full stack developer": {
                "first_seen": "2026-11-10",
                "last_seen": "2026-11-10",
                "source": "theirstack",
            }
        }
        merged = deduplicate_and_mark_reposts(jobs, domain_history=history, today="2026-12-23")
        self.assertEqual(len(merged), 2)

        cs = next(j for j in merged if "Support" in j.title)
        self.assertTrue(cs.repost)
        self.assertEqual(cs.work_mode, "remote")
        self.assertIn("Much longer", cs.description)

        fs = next(j for j in merged if "Full Stack" in j.title)
        self.assertTrue(fs.repost)
        self.assertIn("history_match_since_2026-11-10", fs.repost_evidence or "")

    def test_funding_amount_parsing(self):
        self.assertEqual(parse_amount_usd("125M"), 125_000_000.0)
        self.assertEqual(parse_amount_usd("$1.5B"), 1_500_000_000.0)
        self.assertEqual(parse_amount_usd("500K"), 500_000.0)
        self.assertEqual(format_usd_display(12_500_000), "$12.5M")

    def test_signal_parsing_from_exa_description(self):
        desc = (
            "Its workforce is distributed across 11 countries. "
            "- LinkedIn: linkedin.com/company/pipetechnologies"
        )
        sig = parse_signals_from_description(desc)
        self.assertTrue(sig.linkedin_found)
        self.assertEqual(sig.linkedin_url, "https://linkedin.com/company/pipetechnologies")
        self.assertTrue(sig.distributed_team_signal)

    def test_parallel_company_enrichment_handles_partial_failure(self):
        company = CompanyCandidate(
            company_name="Acme SaaS",
            domain="acme.io",
            website="https://acme.io",
            industry="SaaS",
            employee_count=120,
        )

        async def _failing_jobs(**kwargs):
            raise RuntimeError("TheirStack timeout")

        async def _ok_funding(**kwargs):
            return (
                FundingInfo(
                    total_raised_usd=10_000_000,
                    total_raised_display="$10.0M",
                    latest_round_type="Series A",
                    latest_round_date="2026-06-01",
                    funding_status="verified",
                    source="apollo",
                ),
                {"linkedin_url": "https://linkedin.com/company/acme"},
            )

        async def _ok_signals(**kwargs):
            return CompanySignals(linkedin_url="https://linkedin.com/company/acme", linkedin_found=True)

        async def _score(comp, enr):
            return ScoredLead(
                company=comp,
                enrichment=enr,
                score=compute_lead_score(comp, enr, SemanticJobAnalysis()),
            )

        lead = asyncio.run(
            enrich_and_score_company(
                company=company,
                domain_history={},
                theirstack_semaphore=asyncio.Semaphore(2),
                job_fn=_failing_jobs,
                funding_fn=_ok_funding,
                signal_fn=_ok_signals,
                score_fn=_score,
            )
        )
        self.assertIn("job_tool", lead.enrichment.errors)
        self.assertEqual(lead.enrichment.funding.funding_status, "verified")
        self.assertTrue(lead.enrichment.signals.linkedin_found)

    def test_storage_roundtrip_scored_csv_and_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            history = {}
            jobs = [JobPosting(title="Bookkeeper", date_posted="2026-12-20", within_7d=True, source="theirstack")]
            update_job_history("acme.io", jobs, history, today="2026-12-23")
            save_job_history(history, outputs_dir=out_dir)
            loaded_hist = load_job_history(outputs_dir=out_dir)
            self.assertIn("acme.io", loaded_hist)

            c1 = CompanyCandidate(company_name="Low Co", domain="low.io", employee_count=20)
            c2 = CompanyCandidate(company_name="High Co", domain="high.io", industry="SaaS", employee_count=120)

            from schemas.enrichment import CompanyEnrichment

            lead1 = ScoredLead(
                company=c1,
                enrichment=CompanyEnrichment(domain="low.io", company_name="Low Co"),
                score=compute_lead_score(c1, CompanyEnrichment(domain="low.io", company_name="Low Co"), SemanticJobAnalysis()),
            )
            enr2 = CompanyEnrichment(
                domain="high.io",
                company_name="High Co",
                jobs=[JobPosting(title="QA Engineer", date_posted="2026-12-20", work_mode="remote", within_7d=True)],
                funding=FundingInfo(latest_round_type="Series A", latest_round_date="2026-08-01", funding_status="verified"),
                signals=CompanySignals(linkedin_found=True, distributed_team_signal=True),
            )
            lead2 = ScoredLead(
                company=c2,
                enrichment=enr2,
                score=compute_lead_score(c2, enr2, SemanticJobAnalysis()),
            )

            csv_path, json_path = save_scored_outputs([lead1, lead2], outputs_dir=out_dir)
            self.assertTrue(csv_path.exists())
            self.assertTrue(json_path.exists())
            rows = load_companies_from_csv(csv_path=csv_path)
            # Highest total_score should be written first
            self.assertEqual(rows[0].company_name, "High Co")

            # Merging a third lead must keep lead1 & lead2
            c3 = CompanyCandidate(company_name="Third Co", domain="third.io", employee_count=80)
            lead3 = ScoredLead(
                company=c3,
                enrichment=CompanyEnrichment(domain="third.io", company_name="Third Co"),
                score=compute_lead_score(c3, CompanyEnrichment(domain="third.io", company_name="Third Co"), SemanticJobAnalysis()),
            )
            save_scored_outputs([lead3], outputs_dir=out_dir, merge_existing=True)
            merged_rows = load_companies_from_csv(csv_path=csv_path)
            self.assertEqual(len(merged_rows), 3)


if __name__ == "__main__":
    unittest.main()
