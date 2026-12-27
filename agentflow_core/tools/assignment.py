"""Tool assignment defaults and validation for authored overrides."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from agentflow_core.approval_config import ApprovalTimeoutSeconds
from agentflow_core.catalog.assignment import AssignmentSource, ToolAssignmentSource


class ToolAssignmentOverrides(BaseModel):
    """Portable, authored agent-tool settings; requirement bookkeeping is not authored configuration."""

    model_config = ConfigDict(extra="forbid")
    require_approval: StrictBool | None = None
    approval_timeout: ApprovalTimeoutSeconds | None = None
    execution_timeout: float | None = Field(default=None, strict=True, ge=1, le=300)

    @model_validator(mode="after")
    def validate_approval_timeout(self) -> "ToolAssignmentOverrides":
        if self.approval_timeout is not None and self.require_approval is not True:
            raise ValueError("approval_timeout requires require_approval=true")
        return self


SYSTEM_DEFAULT_ASSIGNMENT_SOURCE: ToolAssignmentSource = AssignmentSource.SYSTEM_DEFAULT.value
USER_ASSIGNMENT_SOURCE: ToolAssignmentSource = AssignmentSource.USER.value


class ToolAssignmentConfig(BaseModel):
    """The agent's overrides for an assigned tool; an omitted field clears that override."""

    model_config = ConfigDict(extra="forbid")

    approval_required: StrictBool | None = None
    approval_timeout: ApprovalTimeoutSeconds | None = None
    execution_timeout: float | None = Field(default=None, ge=1, le=300)

    @model_validator(mode="after")
    def _timeout_needs_approval(self) -> "ToolAssignmentConfig":
        if self.approval_timeout is not None and self.approval_required is not True:
            raise ValueError("approval_timeout requires approval_required=true")
        return self


def assignment_overrides(body: ToolAssignmentConfig) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    if body.approval_required is not None:
        overrides["require_approval"] = body.approval_required
    if body.approval_timeout is not None:
        overrides["approval_timeout"] = body.approval_timeout
    if body.execution_timeout is not None:
        overrides["execution_timeout"] = body.execution_timeout
    return overrides
