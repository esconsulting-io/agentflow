"""Tool assignment defaults and validation for authored overrides."""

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
