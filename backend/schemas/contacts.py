from typing import Literal, Optional
from pydantic import BaseModel, Field

EmailStatus = Literal["valid", "accept_all", "unverified", "not_found"]


class DecisionMakerContact(BaseModel):
    """Verified decision maker and reachable contact details for a KEEP lead."""

    full_name: str = Field(min_length=1)
    first_name: str = ""
    last_name: str = ""
    title: str = ""
    linkedin_url: Optional[str] = None
    email: Optional[str] = None
    email_status: EmailStatus = "not_found"
    email_source: Optional[str] = None
    phone: Optional[str] = None
    phone_type: Optional[str] = None
    phone_source: Optional[str] = None
    confidence: Optional[int] = None
    notes: str = ""


class LeadContacts(BaseModel):
    """All discovered decision makers for a single qualified company."""

    company_name: str
    domain: str
    tier: str = "medium"
    total_score: int = 0
    decision_makers: list[DecisionMakerContact] = Field(default_factory=list)
    errors: dict[str, str] = Field(default_factory=dict)
