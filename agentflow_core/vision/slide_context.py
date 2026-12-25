"""Trusted, serializable slide candidates for one directly invoked user turn."""

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator

from agentflow_core.attachment_policy import validate_attachment_file_id
from agentflow_core.citations.citation_locator import parse_kb_document_locator

MAX_AUTOMATIC_SOURCES = 4
MAX_AUTOMATIC_SLIDES = 8


class AutomaticSlideContext(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    query: StrictStr
    sources: list[StrictStr] = Field(min_length=1, max_length=MAX_AUTOMATIC_SOURCES)
    omitted_sources: int = Field(default=0, ge=0)

    @field_validator("sources")
    @classmethod
    def validate_sources(cls, sources: list[str]) -> list[str]:
        if len(set(sources)) != len(sources):
            raise ValueError("Automatic slide sources must be distinct")
        for source in sources:
            if source.startswith("kb://"):
                parse_kb_document_locator(source)
            else:
                validate_attachment_file_id(source)
        return sources
