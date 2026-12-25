"""Shared tool approval settings and timeout validation."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

# Up to 24 hours: an unattended automation run waits that long for its owner (A7).
ApprovalTimeoutSeconds = Annotated[int, Field(strict=True, ge=30, le=86400)]
_APPROVAL_TIMEOUT_ADAPTER = TypeAdapter(ApprovalTimeoutSeconds | None)


class ApprovalConfig(BaseModel):
    """Enhanced configuration for tool approval requirements."""

    enabled: bool = True
    timeout_seconds: ApprovalTimeoutSeconds | None = None
    escalate_on_timeout: bool = False
    # False: a run-scoped approval policy of "never" cannot remove this executable's approval.
    policy_overridable: bool = True

    model_config = ConfigDict(frozen=True)

    @model_validator(mode="after")
    def require_timeout_for_escalation(self) -> ApprovalConfig:
        if self.escalate_on_timeout and self.timeout_seconds is None:
            raise ValueError("escalate_on_timeout requires timeout_seconds")
        return self


def validate_approval_timeout_seconds(value: Any, *, field_name: str = "approval_timeout") -> int | None:
    """Validate the shared persisted approval timeout contract."""
    try:
        return _APPROVAL_TIMEOUT_ADAPTER.validate_python(value, strict=True)
    except ValidationError:
        raise ValueError(f"{field_name} must be an integer between 30 and 86400") from None
