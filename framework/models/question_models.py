"""
Question workflow models for structured user elicitation.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TypeAlias
import uuid

from pydantic import BaseModel, Field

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


class QuestionResponse(BaseModel):
    """Structured response to a question request."""

    request_id: str
    responder: str
    answers: dict[str, QuestionAnswer]
    timed_out: bool = False
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class QuestionPermissionError(Exception):
    """Raised when a user is not authorized to answer a question request."""

    def __init__(self, responder: str, request_id: str):
        self.responder = responder
        self.request_id = request_id
        super().__init__(f"User '{responder}' is not authorized to respond to question request '{request_id}'")
