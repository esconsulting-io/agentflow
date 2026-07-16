from datetime import datetime
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from framework.utils.validation import EmailAddress


class DraftMeetingAttachment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_id: str | None = Field(default=None, description="Materialized attachment id.")
    name: str | None = Field(default=None, description="Display filename.")


class ReviewedMeetingAttachment(BaseModel):
    """Exact attachment shape accepted when the user schedules the draft."""

    model_config = ConfigDict(extra="forbid")

    file_id: str = Field(min_length=1)
    name: str | None = Field(default=None, min_length=1)

    @field_validator("file_id", "name")
    @classmethod
    def validate_exact_string(cls, value: str | None) -> str | None:
        if value is not None and value != value.strip():
            raise ValueError("attachment strings cannot contain surrounding whitespace")
        return value


class ReviewedMeetingInviteContent(BaseModel):
    """Exact saved snapshot accepted by the schedule action."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    startDateTime: str = Field(min_length=1)
    endDateTime: str = Field(min_length=1)
    timezone: str | None = None
    attendeeEmails: list[EmailAddress] | None = Field(default=None, max_length=100)
    description: str | None = None
    attachments: list[ReviewedMeetingAttachment] | None = Field(default=None, max_length=20)

    @field_validator("name", "startDateTime", "endDateTime", "timezone")
    @classmethod
    def validate_exact_structured_string(cls, value: str | None) -> str | None:
        if value is not None and (not value or value != value.strip()):
            raise ValueError("meeting fields must be non-empty exact strings")
        return value

    @model_validator(mode="after")
    def validate_time_range(self) -> Self:
        try:
            start = datetime.fromisoformat(self.startDateTime)
            end = datetime.fromisoformat(self.endDateTime)
        except ValueError as exc:
            raise ValueError("meeting datetimes must be valid ISO 8601 values") from exc
        if start.tzinfo is None or start.utcoffset() is None or end.tzinfo is None or end.utcoffset() is None:
            raise ValueError("meeting datetimes must include timezone offsets")
        if end <= start:
            raise ValueError("endDateTime must be after startDateTime")
        return self


class DraftMeetingInviteContent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, description="Meeting title.")
    startDateTime: str | None = Field(default=None, description="ISO start datetime.")
    endDateTime: str | None = Field(default=None, description="ISO end datetime.")
    timezone: str | None = Field(default=None, description="IANA timezone for the invite.")
    attendeeEmails: list[str] | str | None = Field(default=None, description="Attendee emails.")
    description: str | None = None
    attachments: list[DraftMeetingAttachment] | str | None = None


__all__ = [
    "DraftMeetingAttachment",
    "DraftMeetingInviteContent",
    "ReviewedMeetingAttachment",
    "ReviewedMeetingInviteContent",
]
