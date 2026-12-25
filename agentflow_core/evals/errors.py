"""Typed fixture failures shared by the engine and environment simulation."""

from typing import Any

from agentflow_core.exceptions import ToolExecutionError


class EvalEnvironmentDispatchError(ToolExecutionError):
    """A fail-closed eval-environment matching or policy error."""

    def __init__(self, message: str, *, tool_name: str, error_type: str, details: dict[str, Any] | None = None):
        super().__init__(
            message=message,
            tool_name=tool_name,
            details=details or {},
            is_retryable=False,
            error_type=error_type,
        )
