"""Shared validation helpers for goal tools."""

from __future__ import annotations

from typing import Any

from agentflow_core import ToolRuntimeContext
from agentflow_core.exceptions import ToolError
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.utils.validation import is_exact_str


def _tool_error(tool_name: str, message: str) -> ToolError:
    return ToolError(message, tool_name=tool_name, is_retryable=False, error_type="VALIDATION_ERROR")


def _runtime_id(value: Any, field_name: str, tool_name: str) -> str:
    if not is_exact_str(value):
        raise _tool_error(tool_name, f"{field_name} is required")
    return value


def _json_object(value: dict[str, Any] | None, field_name: str, tool_name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise _tool_error(tool_name, f"{field_name} must be a JSON object")
    return dict(value)


async def _active_goal_context(runtime: ToolRuntimeContext, *, tool_name: str) -> tuple[str, str, str, Any]:
    """Return ``(user_id, call_id, conversation_id, snapshot)`` for the conversation's active goal."""
    conversation_id = _runtime_id(runtime.conversation.conversation_id, "conversation_id", tool_name)
    user_id = _runtime_id(runtime.identity.user_id, "user_id", tool_name)
    call_id = _runtime_id(runtime.execution.call_id, "call_id", tool_name)
    snapshot = await GoalService.get_active_goal(conversation_id)
    if snapshot is None:
        raise _tool_error(tool_name, f"{tool_name} requires an active goal in this conversation")
    return user_id, call_id, conversation_id, snapshot
