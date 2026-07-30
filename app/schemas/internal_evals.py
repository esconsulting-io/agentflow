"""Request and response contracts for internal unattended-goal evals."""

from __future__ import annotations

from typing import Annotated, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.goals import GoalContinuationCallbackRequest, GoalStartRequest
from framework.database.base import ConversationPartData
from framework.goals.models import GoalContinuationData, GoalSnapshot


class EvalGoalStartTurnRequest(BaseModel):
    """One fixture-backed unattended goal start turn."""

    model_config = ConfigDict(extra="forbid")

    trigger: Literal["start"]
    goal: GoalStartRequest


class EvalGoalContinuationTurnRequest(BaseModel):
    """One fixture-backed unattended goal continuation turn."""

    model_config = ConfigDict(extra="forbid")

    trigger: Literal["continuation"]
    conversation_id: str = Field(min_length=1)
    continuation: GoalContinuationCallbackRequest

    @field_validator("conversation_id")
    @classmethod
    def _validate_conversation_id(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("conversation_id cannot include leading or trailing whitespace")
        return value


EvalGoalTurnRequest: TypeAlias = Annotated[
    EvalGoalStartTurnRequest | EvalGoalContinuationTurnRequest,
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
