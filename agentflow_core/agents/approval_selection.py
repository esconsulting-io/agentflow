"""Validate explicit approval tool selections before preparing the prompt."""

from typing import TYPE_CHECKING

from agentflow_core.context.tool_context import bind_tool_runtime_scopes
from agentflow_core.exceptions import ToolExecutionError
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.tools.foreground_approvals import foreground_approval_context_is_eligible
from agentflow_core.tools.tool import Tool

if TYPE_CHECKING:
    from agentflow_core.tools.tool_manager import ToolManager


def require_selected_foreground_approval_tools(
    manager: "ToolManager",
    selected_tools: list[str] | None,
    request_context: RuntimeContext,
    *,
    call_id: str,
) -> None:
    """Reject a known impossible explicit selection before any model or prompt-preparation call."""
    if selected_tools is None or not foreground_approval_context_is_eligible(request_context):
        return

    with bind_tool_runtime_scopes(
        knowledge_bases=request_context.knowledge_bases,
        knowledge_base_scope=request_context.knowledge_base_scope,
        skills=request_context.skills,
        artifacts=request_context.artifacts,
        tool_approval_policies=request_context.tool_approval_policies,
        goal_mode_active=request_context.goal_mode_active,
    ):
        for name in selected_tools:
            tool = manager.get_tool(name)
            if not isinstance(tool, Tool):
                continue
            policy = tool._effective_approval_config(manager.get_effective_approval_config(tool.name))
            if policy is not None and policy.enabled and (tool.auth == "user" or policy.escalate_on_timeout):
                raise ToolExecutionError(
                    message=f"The selected tool '{tool.name}' cannot safely pause for approval in this execution mode.",
                    tool_name=tool.name,
                    inputs={},
                    execution_id=call_id,
                    is_retryable=False,
                    error_type="DURABLE_APPROVAL_UNSUPPORTED",
                )
