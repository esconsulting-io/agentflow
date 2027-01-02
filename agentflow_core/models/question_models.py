"""
Question workflow models for structured user elicitation.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import TypeAlias
import uuid

from pydantic import BaseModel, Field, field_validator, model_validator

QuestionAnswer: TypeAlias = str | list[str]


def _normalize_non_blank_text(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("must be a string")
    normalized = value.strip()
    if not normalized:
        raise ValueError("must not be blank")
    return normalized


class QuestionOption(BaseModel):
    """Single selectable option for a question."""

    id: str = Field(..., min_length=1)
    label: str = Field(..., min_length=1)

    @field_validator("id", "label")
    @classmethod
    def normalize_non_blank_text(cls, value: str) -> str:
        return _normalize_non_blank_text(value)


class QuestionItem(BaseModel):
    """Structured question payload presented to the user."""

    id: str = Field(..., min_length=1)
    prompt: str = Field(..., min_length=1)
    options: list[QuestionOption] = Field(default_factory=list)
    allow_multiple: bool = False
    allow_freeform: bool = False

    @field_validator("id", "prompt")
    @classmethod
    def normalize_non_blank_text(cls, value: str) -> str:
        return _normalize_non_blank_text(value)

    @model_validator(mode="after")
    def validate_question_shape(self) -> QuestionItem:
        seen_option_ids: set[str] = set()
        duplicate_option_ids: set[str] = set()
        for option in self.options:
            if option.id in seen_option_ids:
                duplicate_option_ids.add(option.id)
            else:
                seen_option_ids.add(option.id)
        if duplicate_option_ids:
            raise ValueError(f"option ids must be unique; duplicates: {sorted(duplicate_option_ids)}")
        if not self.allow_freeform and len(self.options) < 2:
            raise ValueError("choice questions require at least 2 options unless allow_freeform is true")
        return self


def agent_question_item(raw: Mapping[str, object]) -> QuestionItem:
    """Agent questions always offer text, including choices saved before this policy."""
    question = QuestionItem.model_validate({**raw, "allow_freeform": True})
    # A prompt without choices renders one text field and submits a scalar.
    if not question.options:
        question.allow_multiple = False
    return question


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
    skipped: bool = False
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @model_validator(mode="after")
    def validate_resolution_state(self) -> QuestionResponse:
        if self.timed_out and self.skipped:
            raise ValueError("question response cannot be both timed out and skipped")
        if self.timed_out or self.skipped:
            if self.answers:
                raise ValueError("timed out or skipped question responses must not include answers")
        elif not self.answers:
            raise ValueError("answered question responses must include at least one answer")
        return self


class QuestionPermissionError(Exception):
    """Raised when a user is not authorized to answer a question request."""

    def __init__(self, responder: str, request_id: str):
        self.responder = responder
        self.request_id = request_id
        super().__init__(f"User '{responder}' is not authorized to respond to question request '{request_id}'")
