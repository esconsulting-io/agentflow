"""Canonical ownership values and override keys for persisted agent-tool assignments."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from framework.models.approval_models import ApprovalTimeoutSeconds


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


ToolAssignmentSource = Literal["system_default", "user"]

SYSTEM_DEFAULT_ASSIGNMENT_SOURCE: ToolAssignmentSource = "system_default"
USER_ASSIGNMENT_SOURCE: ToolAssignmentSource = "user"

# ``agent_tools.config`` keys an agent's assignment sets to override the tool's catalog approval and timeout.
ASSIGNMENT_OVERRIDE_KEYS: frozenset[str] = frozenset({"require_approval", "approval_timeout", "execution_timeout"})
