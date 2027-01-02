"""Shared decision inbox contracts. External creation limits do not truncate chat questions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re
from typing import Annotated, Literal

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.question_models import QuestionAnswer, QuestionItem, QuestionOption
from agentflow_core.security.url_safety import parse_http_url
from agentflow_core.utils.validation import require_exact_str

__all__ = [
    "AnswerDecision",
    "CreateDecision",
    "Decision",
    "DecisionFilter",
    "DecisionOption",
    "DecisionPage",
    "DecisionStatus",
    "InboxContext",
]


DecisionFilter = Literal["pending", "closed", "all"]
DecisionStatus = Literal["pending", "answered", "skipped", "withdrawn"]


@dataclass(frozen=True, slots=True, kw_only=True)
class InboxContext:
    """Trusted request identity. MCP supplies a verified grant ID and its client ID."""

    tenant: str
    principal: AuthenticatedPrincipal
    connection_id: str | None
    client_id: str | None


def _text(value: str) -> str:
    if "\x00" in value:
        raise ValueError("NUL characters are unsupported")
    return value


def _required(value: str) -> str:
    return _text(require_exact_str(value, "Value"))


_Required = Annotated[str, AfterValidator(_required), Field(min_length=1)]
_OptionId = Annotated[_Required, Field(max_length=64)]
_Answer = Annotated[str, AfterValidator(_text), Field(max_length=4000)]


class _InboxModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class DecisionOption(_InboxModel):
    id: _OptionId
    label: _Required = Field(max_length=120)


class CreateDecision(_InboxModel):
    title: _Required = Field(max_length=200)
    context: Annotated[str, AfterValidator(_text)] | None = Field(default=None, max_length=4000)
    options: list[DecisionOption] = Field(min_length=2, max_length=6, strict=True)
    recommended_option_id: _OptionId | None = None
    source: _Required = Field(max_length=80)
    link: _Required | None = Field(default=None, max_length=2048)
    due_at: AwareDatetime | None = None
    idempotency_key: _Required = Field(max_length=200)

    @field_validator("due_at", mode="before")
    @classmethod
    def validate_due_at(cls, value: object) -> object:
        if value is None or isinstance(value, datetime):
            return value
        if not isinstance(value, str) or not re.match(r"^\d{4}-\d{2}-\d{2}T", value):
            raise ValueError("Expected an ISO timestamp with a time zone")
        return value

    @field_validator("link")
    @classmethod
    def validate_link(cls, value: str | None) -> str | None:
        if value is not None:
            if "\\" in value or any(char.isspace() or ord(char) < 32 for char in value):
                raise ValueError("Invalid link")
            parse_http_url(value)
        return value

    @model_validator(mode="after")
    def validate_choices(self) -> CreateDecision:
        ids = {option.id for option in self.options}
        if len(ids) != len(self.options):
            raise ValueError("Option IDs must be unique")
        if self.recommended_option_id is not None and self.recommended_option_id not in ids:
            raise ValueError("The recommendation must identify one of the options")
        return self

    def question(self) -> QuestionItem:
        return QuestionItem(
            id="choice",
            prompt=self.title,
            options=[QuestionOption(id=option.id, label=option.label) for option in self.options],
            allow_freeform=True,
        )


class AnswerDecision(_InboxModel):
    answers: dict[_Required, _Answer | list[_Answer]] = Field(default_factory=dict)


class Decision(_InboxModel):
    id: str
    kind: Literal["agent_question", "request"]
    status: DecisionStatus
    title: str
    context: str | None
    questions: list[QuestionItem]
    recommended_option_id: str | None
    source: str
    link: str | None
    due_at: AwareDatetime | None
    conversation_id: str | None
    conversation_title: str | None
    answers: dict[str, QuestionAnswer] | None
    created_at: AwareDatetime
    closed_at: AwareDatetime | None


class DecisionPage(_InboxModel):
    decisions: list[Decision]
    next_cursor: str | None
