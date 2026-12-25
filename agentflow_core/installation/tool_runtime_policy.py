"""Installation restrictions shared by selection and every Tool execution path."""

from agentflow_core.exceptions import ToolExecutionError
from agentflow_core.installation.contributions import extension_contribution_registry


def require_tool_runtime_enabled(tool_name: str, *, call_id: str | None = None) -> None:
    if not extension_contribution_registry.is_tool_runtime_enabled(tool_name):
        raise ToolExecutionError(
            message=f"Tool '{tool_name}' is disabled by installation policy.",
            tool_name=tool_name,
            execution_id=call_id,
            is_retryable=False,
            error_type="TOOL_DISABLED_BY_POLICY",
        )
