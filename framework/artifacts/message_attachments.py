from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class MessageAttachmentContent(BaseModel):
    """Canonical persisted attachment shape for communication drafts."""

    model_config = ConfigDict(extra="forbid")

    file_id: str | None = Field(default=None, min_length=1)
    name: str = Field(min_length=1)
    size: int | None = Field(default=None, ge=0)
    type: str | None = None
    content_type: str | None = None

    @model_validator(mode="before")
    @classmethod
    def strip_materialization_transport_fields(cls, value: Any) -> Any:
        if not isinstance(value, dict) or not value.get("file_id"):
            return value
        canonical = dict(value)
        canonical.pop("art_id", None)
        canonical.pop("format", None)
        return canonical


__all__ = ["MessageAttachmentContent"]
