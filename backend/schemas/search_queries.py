from typing import Any, Literal
from pydantic import BaseModel, Field

SourceName = Literal["serper", "exa", "theirstack"]


class MarketSlice(BaseModel):
    """A single (sub-niche x region) market pocket used to discover fresh companies."""

    sub_niche: str
    region_or_city: str
    country: str


class SourceQuery(BaseModel):
    """Source-specific query payload tailored for one search provider."""

    source: SourceName
    query_text: str
    filters: dict[str, Any] = Field(default_factory=dict)
    industry: str
    target_countries: list[str] = Field(default_factory=list)
    employee_min: int = 50
    employee_max: int = 1000
    market_slice: MarketSlice | None = None


class SourceQueryBatch(BaseModel):
    """Parallel batches of N tailored queries, one list per search source."""

    serper: list[SourceQuery] = Field(default_factory=list)
    exa: list[SourceQuery] = Field(default_factory=list)
    theirstack: list[SourceQuery] = Field(default_factory=list)

    def max_rounds(self) -> int:
        return max(len(self.serper), len(self.exa), len(self.theirstack), 0)
