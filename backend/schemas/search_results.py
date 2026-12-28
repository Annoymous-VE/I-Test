from typing import Literal, Optional
from pydantic import BaseModel, Field

RejectionReason = Literal[
    "none",
    "job_board",
    "mnc_or_enterprise",
    "consulting_or_staffing",
    "freelancer_marketplace",
    "no_website",
    "blog_or_media",
    "vc_or_directory",
    "academic_or_gov",
    "personal_site",
    "wrong_industry",
    "wrong_country",
    "wrong_size",
]


class ClassificationResult(BaseModel):
    """Structured output returned by the Groq classifier for one company candidate."""

    domain: str
    status: Literal["passed", "failed"]
    reason: RejectionReason = "none"
    cleaned_company_name: Optional[str] = None


class CompanyCandidate(BaseModel):
    """Core information per discovered company."""

    company_name: str = Field(min_length=1)
    website: Optional[str] = None
    domain: Optional[str] = None

    country: Optional[str] = None
    city: Optional[str] = None
    industry: Optional[str] = None
    company_type: Optional[str] = None
    founded_year: Optional[int] = None

    employee_count: Optional[int] = None
    company_description: Optional[str] = None

    source_urls: list[str] = Field(default_factory=list)
    source: Optional[str] = None
