"""Immutable discovery configuration and the origin of a submitted URL."""

from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field


class DiscoveryConfiguration(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_id: str = Field(default_factory=lambda: uuid4().hex)
    include_keywords: tuple[str, ...] = ()
    exclude_keywords: tuple[str, ...] = ()
    matching_mode: Literal["ALL", "ANY"]
    query: str | None = None

    @property
    def keyword(self) -> str | None:
        separator = " AND " if self.matching_mode == "ALL" else " OR "
        return separator.join(self.include_keywords) or None


class DiscoveryProvenance(BaseModel):
    model_config = ConfigDict(frozen=True)

    configuration: DiscoveryConfiguration
    original_candidate_url: str


class InputProvenance(BaseModel):
    model_config = ConfigDict(frozen=True)

    origin: Literal["discovery", "manual", "file", "recollection"]
    discovery: DiscoveryProvenance | None = None
    assigned_keyword: str | None = None

    @property
    def keyword(self) -> str | None:
        if self.discovery:
            return self.discovery.configuration.keyword
        return self.assigned_keyword
