"""Shared payload helpers for durable background completion follow-ups."""

from __future__ import annotations

from typing import Any

from framework.services.execution_contract import validate_terminal_outcome
from framework.utils.validation import require_non_empty_str


def background_follow_up_seed_part_id(job_id: str) -> str:
    return f"msg_bg_{require_non_empty_str(job_id, 'job_id')}"


def background_follow_up_call_id(job_id: str) -> str:
    return f"agent_bg_follow_up_{require_non_empty_str(job_id, 'job_id')}"


def background_result_output_data(result: Any) -> dict[str, Any] | None:
    if isinstance(result, dict):
        return result
    if isinstance(result, str):
        return {"result": result, "type": "string"}
    if result is not None:
        return {"result": str(result), "type": "other"}
    return None


def background_result_extra_metadata(result: Any) -> dict[str, Any] | None:
    if not isinstance(result, dict):
        return None
    raw_terminal_outcome = result.get("terminal_outcome")
    if raw_terminal_outcome is None:
        return None
    if not isinstance(raw_terminal_outcome, str):
        raise ValueError("terminal_outcome must be a string")
    terminal_outcome = validate_terminal_outcome(raw_terminal_outcome)
    if terminal_outcome is None:
        return None
    return {"terminal_outcome": terminal_outcome}


def build_background_completion_follow_up_payload(
    *,
    job_id: str,
    conversation_id: str,
    role: str,
    tool_name: str,
    tool_call_id: str,
    success: bool,
    result: Any,
    trigger_type: str | None = None,
    trigger_display: str | None = None,
) -> dict[str, Any]:
    if not isinstance(success, bool):
        raise ValueError("success must be a bool")
    resolved_role = require_non_empty_str(role, "role")
    normalized_role = resolved_role.replace("-", "_")
    payload: dict[str, Any] = {
        "job_id": require_non_empty_str(job_id, "job_id"),
        "conversation_id": require_non_empty_str(conversation_id, "conversation_id"),
        "role": resolved_role,
        "tool_name": require_non_empty_str(tool_name, "tool_name"),
        "tool_call_id": require_non_empty_str(tool_call_id, "tool_call_id"),
        "success": success,
        "result": result,
        "trigger_type": require_non_empty_str(trigger_type or f"background_{normalized_role}", "trigger_type"),
        "trigger_display": require_non_empty_str(
            trigger_display or f"Background {resolved_role} completed",
            "trigger_display",
        ),
    }
    return payload
