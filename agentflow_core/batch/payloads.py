"""Strict shared fragments of durable async-job payloads."""

from typing import Annotated, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, ValidationInfo, field_validator, model_validator

from agentflow_core.utils.validation import is_exact_str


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
    if not is_exact_str(value):
        raise ValueError("must be nonempty without surrounding whitespace")
    return value


JobText = Annotated[str, AfterValidator(_exact_job_text)]
