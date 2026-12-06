"""Strict shared fragments of durable async-job payloads."""

from collections.abc import Mapping
from typing import Annotated, Any, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator


class AsyncJobTarget(BaseModel):
    """Explicit identities cannot be discarded in favor of another routing field."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    agent_id: str | None = None
    conversation_id: str | None = None

    @field_validator("agent_id", "conversation_id")
    @classmethod
    def exact_identity(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is not None:
            if not value:
                raise ValueError(f"{info.field_name} must be nonempty when provided")
            if value != value.strip():
                raise ValueError(f"{info.field_name} cannot include leading or trailing whitespace")
        return value

    @model_validator(mode="after")
    def has_target(self) -> Self:
        if self.agent_id is None and self.conversation_id is None:
            raise ValueError("agent_id or conversation_id is required for async job dispatch")
        return self


def _exact_job_text(value: str) -> str:
    if not value or value != value.strip():
        raise ValueError("must be nonempty without surrounding whitespace")
    return value


JobText = Annotated[str, AfterValidator(_exact_job_text)]


class GoalVersionPayload(BaseModel):
    """A routing fragment; unrelated saved authorization fields remain with their owners."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    goal_id: JobText
    goal_version: int = Field(gt=0)

    @classmethod
    def from_request(cls, payload: Mapping[str, Any]) -> Self:
        return cls.model_validate({name: payload[name] for name in cls.model_fields if name in payload})


class GoalProgressPayload(GoalVersionPayload):
    reason_key: JobText
    eval_environment: JobText | None = None
    wake_reason: JobText | None = None
    wake_payload: dict[str, Any] | None = None

    @model_validator(mode="after")
    def progress_wake(self) -> Self:
        if (self.wake_reason is None) != (self.wake_payload is None):
            raise ValueError("wake_reason and wake_payload must be provided together")
        if self.wake_reason is not None:
            # goal_wake calls the enqueue service; defer this import until validation.
            from framework.services.goal_wake import (  # noqa: PLC0415  # LAYER-1: cycle via framework.services.goal_wake
                PROGRESS_WAKE_REASONS,
                WakeReason,
            )

            reason = WakeReason(self.wake_reason)
            if reason not in PROGRESS_WAKE_REASONS:
                raise ValueError(f"Goal progress job cannot dispatch {reason.value}")
        return self
