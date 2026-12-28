from typing import Literal, Optional
from pydantic import BaseModel, Field

from schemas.enrichment import CompanyEnrichment
from schemas.search_results import CompanyCandidate

LeadTier = Literal["high", "medium", "watchlist", "reject"]


class CriterionScore(BaseModel):
    """Score and concise audit reason for a single rubric criterion."""

    score: int = Field(ge=0)
    max_score: int = Field(ge=1)
    reason: str = ""


class EnrichmentChecks(BaseModel):
    """Alignment status of the 3 enrichment checks (without Glassdoor)."""

    funding: bool = False
    linkedin_profile: bool = False
    jobs_or_career: bool = False


class RoleExecutionVerdict(BaseModel):
    """Strict LLM output for a single role's VE deliverability."""

    title: str
    score: int = Field(ge=0, le=3)
    matched_category: Optional[str] = None
    reason: str = ""


class SemanticJobAnalysis(BaseModel):
    """Strict JSON schema returned by the single batched Groq call per company."""

    role_verdicts: list[RoleExecutionVerdict] = Field(default_factory=list)
    strong_jd_pain: bool = False
    moderate_jd_pain: bool = False
    pain_evidence: Optional[str] = None


class LeadScore(BaseModel):
    """Full 7-criterion scoring breakdown (0-17 total)."""

    execution_signal: CriterionScore
    hiring_intent: CriterionScore
    industry_fit: CriterionScore
    remote_readiness: CriterionScore
    buying_trigger: CriterionScore
    repost_bonus: CriterionScore
    enrichment_confidence: CriterionScore
    total_score: int = Field(ge=0, le=17)
    tier: LeadTier = "reject"
    enrichment_checks: EnrichmentChecks = Field(default_factory=EnrichmentChecks)


class ScoredLead(BaseModel):
    """Final enriched and scored company record."""

    company: CompanyCandidate
    enrichment: CompanyEnrichment
    score: LeadScore
