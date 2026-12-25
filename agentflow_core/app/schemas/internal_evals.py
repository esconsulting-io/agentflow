"""Request and response contracts for internal unattended-goal evals."""

from __future__ import annotations

from typing import Annotated, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agentflow_core.database.base import ConversationPartData
from agentflow_core.goals.models import SUMMARY_MAX_CHARS, GoalContinuationData, GoalContinuationRequest, GoalSnapshot
from agentflow_core.utils.validation import is_unpadded_str


class EvalGoalStartTurnRequest(BaseModel):
    """Collect one eval-environment-backed unattended goal start turn after public seeding."""

    model_config = ConfigDict(extra="forbid")

    trigger: Literal["start"]
    conversation_id: str = Field(min_length=1)

    @field_validator("conversation_id")
    @classmethod
    def _validate_conversation_id(cls, value: str) -> str:
        if not is_unpadded_str(value):
            raise ValueError("conversation_id cannot include leading or trailing whitespace")
        return value


class EvalGoalWakeRequest(BaseModel):
    """Eval-authored wake data; the endpoint owns workflow identity."""

    model_config = ConfigDict(extra="forbid")

    summary: str | None = Field(default=None, min_length=1, max_length=SUMMARY_MAX_CHARS)
    source_event_id: str | None = Field(default=None, min_length=1, max_length=255)
    idempotency_key: str = Field(min_length=1, max_length=255)
    metadata: dict[str, object] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_wake_contract(self) -> EvalGoalWakeRequest:
        self.to_continuation_request(actor_id=None)
        return self

    def to_continuation_request(self, *, actor_id: str | None) -> GoalContinuationRequest:
        return GoalContinuationRequest(
            actor_type="workflow",
            actor_id=actor_id,
            summary=self.summary,
            source_event_id=self.source_event_id,
            idempotency_key=self.idempotency_key,
            metadata=self.metadata,
        )


class EvalGoalContinuationTurnRequest(BaseModel):
    """One eval-environment-backed unattended goal continuation turn."""

    model_config = ConfigDict(extra="forbid")

    trigger: Literal["continuation"]
    conversation_id: str = Field(min_length=1)
    continuation: EvalGoalWakeRequest

    @field_validator("conversation_id")
    @classmethod
    def _validate_conversation_id(cls, value: str) -> str:
        if not is_unpadded_str(value):
            raise ValueError("conversation_id cannot include leading or trailing whitespace")
        return value


class EvalGoalTimerTurnRequest(BaseModel):
    """Fire the active continuation's persisted internal timer."""

    model_config = ConfigDict(extra="forbid")

    trigger: Literal["timer"]
    conversation_id: str = Field(min_length=1)
    branch_id: str = Field(min_length=1, max_length=255)

    @field_validator("conversation_id", "branch_id")
    @classmethod
    def _validate_exact_string(cls, value: str) -> str:
        if not is_unpadded_str(value):
            raise ValueError("value cannot include leading or trailing whitespace")
        return value


EvalGoalTurnRequest: TypeAlias = Annotated[
    EvalGoalStartTurnRequest | EvalGoalContinuationTurnRequest | EvalGoalTimerTurnRequest,
    Field(discriminator="trigger"),
]


class EvalGoalTurnResponse(BaseModel):
    """Transcript and durable state produced by one unattended goal turn."""

    model_config = ConfigDict(extra="forbid")

    conversation_id: str
    conversation_run_id: str
    root_call_id: str
    transcript: list[ConversationPartData]
    goal: GoalSnapshot
    continuations: list[GoalContinuationData]
