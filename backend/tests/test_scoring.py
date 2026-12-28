import unittest
from datetime import datetime

from schemas.enrichment import CompanyEnrichment, CompanySignals, FundingInfo, JobPosting
from schemas.scoring import RoleExecutionVerdict, SemanticJobAnalysis
from schemas.search_results import CompanyCandidate
from tools.scoring import (
    compute_lead_score,
    extract_job_signal_excerpt,
    score_buying_trigger,
    score_enrichment_confidence,
    score_hiring_intent,
    score_industry_fit,
    score_remote_readiness,
    score_repost_bonus,
    tier_from_score,
)


class TestScoringFramework(unittest.TestCase):
    def setUp(self):
        self.ref_date = datetime(2026, 12, 23)

    def test_hiring_intent_boundaries(self):
        # 3 same roles + reposted within 60d -> 3
        jobs_3 = [
            JobPosting(title="React Developer (Remote)", date_posted="2026-12-10", repost=True),
            JobPosting(title="React Developer - US", date_posted="2026-12-15"),
            JobPosting(title="React Developer", date_posted="2026-12-20"),
        ]
        self.assertEqual(score_hiring_intent(jobs_3, self.ref_date).score, 3)

        # 3 same roles without repost -> 2
        jobs_2 = [
            JobPosting(title="React Developer", date_posted="2026-12-10"),
            JobPosting(title="React Developer", date_posted="2026-12-15"),
            JobPosting(title="React Developer", date_posted="2026-12-20"),
        ]
        self.assertEqual(score_hiring_intent(jobs_2, self.ref_date).score, 2)

        # Long-open single role (45+ days) -> 1
        jobs_1 = [JobPosting(title="QA Engineer", date_posted="2026-10-01")]
        self.assertEqual(score_hiring_intent(jobs_1, self.ref_date).score, 1)

        # Single fresh role -> 0
        jobs_0 = [JobPosting(title="QA Engineer", date_posted="2026-12-20")]
        self.assertEqual(score_hiring_intent(jobs_0, self.ref_date).score, 0)

    def test_industry_fit_boundaries(self):
        # Core SaaS + 50-300 + Series A -> 2
        c_core = CompanyCandidate(company_name="CoreSaaS", industry="Software / SaaS", employee_count=120)
        e_core = CompanyEnrichment(
            domain="core.io",
            company_name="CoreSaaS",
            funding=FundingInfo(latest_round_type="Series A", funding_status="verified"),
        )
        self.assertEqual(score_industry_fit(c_core, e_core).score, 2)

        # Adjacent Fintech -> 1
        c_adj = CompanyCandidate(company_name="FinCo", industry="Fintech", employee_count=120)
        self.assertEqual(score_industry_fit(c_adj, e_core).score, 1)

        # Outside industry + outside size + unverified funding -> 0
        c_out = CompanyCandidate(company_name="MegaLogistics", industry="Trucking", employee_count=900)
        e_out = CompanyEnrichment(domain="mega.com", company_name="MegaLogistics")
        self.assertEqual(score_industry_fit(c_out, e_out).score, 0)

    def test_remote_readiness_boundaries(self):
        e2 = CompanyEnrichment(
            domain="r.io",
            company_name="R",
            jobs=[JobPosting(title="Dev", work_mode="remote")],
            signals=CompanySignals(distributed_team_signal=True, distributed_signal_evidence="11 countries"),
        )
        self.assertEqual(score_remote_readiness(e2).score, 2)

        e1 = CompanyEnrichment(
            domain="r.io",
            company_name="R",
            jobs=[JobPosting(title="Dev", work_mode="remote")],
            signals=CompanySignals(distributed_team_signal=False),
        )
        self.assertEqual(score_remote_readiness(e1).score, 1)

        e0 = CompanyEnrichment(
            domain="r.io",
            company_name="R",
            jobs=[JobPosting(title="Dev", work_mode="onsite")],
        )
        self.assertEqual(score_remote_readiness(e0).score, 0)

    def test_buying_trigger_and_repost_and_confidence(self):
        e = CompanyEnrichment(
            domain="acme.io",
            company_name="Acme",
            jobs=[JobPosting(title="Support", date_posted="2026-12-01", repost=True, repost_evidence="theirstack_reposted_flag")],
            funding=FundingInfo(latest_round_date="2026-06-01", funding_status="verified"),
            signals=CompanySignals(linkedin_found=True),
        )
        sem = SemanticJobAnalysis(
            role_verdicts=[RoleExecutionVerdict(title="Support", score=3, reason="VE match")],
            strong_jd_pain=True,
        )
        self.assertEqual(score_buying_trigger(e, sem, exec_score=3, ref_date=self.ref_date).score, 3)
        self.assertEqual(score_repost_bonus(e.jobs).score, 2)
        conf, checks = score_enrichment_confidence(e)
        self.assertEqual(conf.score, 2)
        self.assertTrue(checks.funding and checks.linkedin_profile and checks.jobs_or_career)

        # Full total score calculation (max 17)
        c = CompanyCandidate(company_name="Acme", industry="SaaS", employee_count=120)
        lead_score = compute_lead_score(c, e, sem, ref_date=self.ref_date)
        self.assertGreaterEqual(lead_score.total_score, 13)
        self.assertEqual(lead_score.tier, "high")

    def test_tier_from_score_boundaries(self):
        self.assertEqual(tier_from_score(17), "high")
        self.assertEqual(tier_from_score(13), "high")
        self.assertEqual(tier_from_score(12), "medium")
        self.assertEqual(tier_from_score(9), "medium")
        self.assertEqual(tier_from_score(8), "watchlist")
        self.assertEqual(tier_from_score(6), "watchlist")
        self.assertEqual(tier_from_score(5), "reject")
        self.assertEqual(tier_from_score(0), "reject")

    def test_extract_job_signal_excerpt_keeps_pain_and_drops_boilerplate(self):
        long_jd = (
            "We are hiring a Support Specialist to join our fast-moving team. "
            + ("General company background sentence about our mission and values. " * 20)
            + "We are an equal opportunity employer without regard to race or protected veteran status. "
            + "Full medical, dental and vision benefits plus 401(k) matching. "
            + "Our ticket volume is growing rapidly and we need help clearing the onboarding backlog for new clients."
        )
        excerpt = extract_job_signal_excerpt(long_jd, max_chars=1200)
        self.assertIn("ticket volume is growing rapidly", excerpt)
        self.assertNotIn("equal opportunity employer", excerpt.lower())
        self.assertLessEqual(len(excerpt), 1200)


if __name__ == "__main__":
    unittest.main()
