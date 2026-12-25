"""Source definitions shared by knowledge-base drafts and catalog authoring."""

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictStr, field_validator

from agentflow_core.attachment_policy import validate_attachment_file_id
from agentflow_core.icons.contracts import IconSelection
from agentflow_core.knowledge.constants import MAX_KB_CRAWL_DEPTH, MAX_KB_CRAWL_PAGES, MIN_KB_CRAWL_DEPTH

MAX_KB_DRAFT_ATTACHMENTS = 10


class WebsiteSource(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["website"]
    url: StrictStr = Field(min_length=1)
    max_crawl_depth: int = Field(default=3, strict=True, ge=MIN_KB_CRAWL_DEPTH, le=MAX_KB_CRAWL_DEPTH)
    max_crawl_pages: int = Field(default=20, strict=True, ge=1, le=MAX_KB_CRAWL_PAGES)


class AttachmentSource(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["files"]
    file_ids: list[Annotated[StrictStr, AfterValidator(validate_attachment_file_id)]] = Field(
        min_length=1, max_length=MAX_KB_DRAFT_ATTACHMENTS
    )

    @field_validator("file_ids")
    @classmethod
    def unique_files(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("file_ids must be unique")
        return value


class KnowledgeBaseCreateDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: StrictStr = Field(min_length=1, max_length=255)
    description: StrictStr = Field(min_length=1)
    source: Annotated[WebsiteSource | AttachmentSource, Field(discriminator="type")]
    tags: list[StrictStr] = Field(default_factory=list, max_length=20)
    icon: IconSelection = "book"
