"""
Question workflow models for structured user elicitation.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import TypeAlias

from pydantic import BaseModel, ConfigDict, Field, model_validator

QuestionAnswer: TypeAlias = str | list[str]


class QuestionOption(BaseModel):
    """Single selectable option for a question."""

    id: str = Field(..., min_length=1)
    label: str = Field(..., min_length=1)


class QuestionItem(BaseModel):
    """Structured question payload presented to the user."""

    id: str = Field(..., min_length=1)
    prompt: str = Field(..., min_length=1)
    options: list[QuestionOption] = Field(..., min_length=2)
    allow_multiple: bool = False
    allow_freeform: bool = False


class QuestionRequest(BaseModel):
    """Active question request waiting for a user response."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    tool_name: str
    questions: list[QuestionItem] = Field(..., min_length=1)
    conversation_id: str | None = None
    user_id: str | None = None
    call_id: str | None = None
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    timeout_seconds: int = Field(300, ge=30, le=3600)
    expires_at: datetime | None = None

    model_config = ConfigDict(validate_assignment=True)

    @model_validator(mode="before")
    @classmethod
    def _set_expiration(cls, values):
        if isinstance(values, dict) and ("expires_at" not in values or values["expires_at"] is None):
            timestamp = values.get("timestamp", datetime.now(timezone.utc))
            timeout = values.get("timeout_seconds", 300)
            values["expires_at"] = timestamp + timedelta(seconds=timeout)
        return values

    def is_expired(self) -> bool:
        return bool(self.expires_at and datetime.now(timezone.utc) > self.expires_at)

    def time_remaining(self) -> int:
        if not self.expires_at:
            return 0
        if self.is_expired():
            return 0
        remaining = (self.expires_at - datetime.now(timezone.utc)).total_seconds()
        return max(0, int(remaining))


class QuestionResponse(BaseModel):
    """Structured response to a question request."""

    request_id: str
    responder: str
    answers: dict[str, QuestionAnswer]
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class QuestionPermissionError(Exception):
    """Raised when a user is not authorized to answer a question request."""

    def __init__(self, responder: str, request_id: str):
        self.responder = responder
        self.request_id = request_id
        super().__init__(
            f"User '{responder}' is not authorized to respond to question request '{request_id}'"
        )
