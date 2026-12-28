from typing import Literal, Optional
from pydantic import BaseModel, Field

EmploymentType = Literal["full_time", "part_time", "internship", "contract", "unknown"]
WorkMode = Literal["remote", "hybrid", "onsite", "unknown"]
JobSource = Literal["theirstack", "career_page", "linkedin"]
FundingStatus = Literal["verified", "partial", "bootstrapped", "unverified", "none"]


class JobPosting(BaseModel):
    """Minimal, normalized job posting collected from career pages, LinkedIn, or TheirStack."""

    title: str = Field(min_length=1)
    description: str = ""
    date_posted: str = ""
    employment_type: EmploymentType = "unknown"
    location: Optional[str] = None
    work_mode: WorkMode = "unknown"
    repost: bool = False
    repost_evidence: Optional[str] = None
    within_7d: bool = False
    source: JobSource = "theirstack"
    url: Optional[str] = None


class FundingRound(BaseModel):
    """Single funding round detail."""

    round_type: str = "Unknown"
    amount_usd: Optional[float] = None
    amount_display: Optional[str] = None
    announced_date: Optional[str] = None
    investors: list[str] = Field(default_factory=list)


class FundingInfo(BaseModel):
    """Minimal, structured funding profile for a company."""

    total_raised_usd: Optional[float] = None
    total_raised_display: Optional[str] = None
    latest_round_type: Optional[str] = None
    latest_round_date: Optional[str] = None
    rounds: list[FundingRound] = Field(default_factory=list)
    funding_status: FundingStatus = "unverified"
    source: Optional[str] = None
    source_urls: list[str] = Field(default_factory=list)


class CompanySignals(BaseModel):
    """Lightweight non-job, non-funding company signals (LinkedIn profile & remote team cues)."""

    linkedin_url: Optional[str] = None
    linkedin_found: bool = False
    distributed_team_signal: bool = False
    distributed_signal_evidence: Optional[str] = None
    employee_count_verified: Optional[int] = None


class CompanyEnrichment(BaseModel):
    """Combined enrichment output from parallel job, funding, and signal lookups."""

    domain: str
    company_name: str
    jobs: list[JobPosting] = Field(default_factory=list)
    funding: FundingInfo = Field(default_factory=FundingInfo)
    signals: CompanySignals = Field(default_factory=CompanySignals)
    errors: dict[str, str] = Field(default_factory=dict)
