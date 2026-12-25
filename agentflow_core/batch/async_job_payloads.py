"""Validation of persisted async tool and sub-agent job payloads before the worker dispatches them."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from agentflow_core.content_sources.registry import extension_registry
from agentflow_core.tool_auth import require_connected_tool_account, validate_tool_execution_policy
from agentflow_core.utils.validation import require_trimmed_str

BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS = 900.0
ASYNC_JOB_HEARTBEAT_INTERVAL_SECONDS = 30.0


def _normalize_background_timeout_seconds(value: Any) -> float:
    if value is None:
        return BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("timeout_seconds must be a positive number when provided")
    timeout_seconds = float(value)
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be greater than zero")
    return timeout_seconds


def _optional_bool_from_payload(value: Any, field_name: str) -> bool:
    if value is None:
        return False
    if type(value) is not bool:
        raise ValueError(f"{field_name} must be a boolean")
    return value


def _nullable_bool_from_payload(value: Any, field_name: str) -> bool | None:
    if value is not None and type(value) is not bool:
        raise ValueError(f"{field_name} must be a boolean when provided")
    return value


def _delegated_started_at_from_payload(value: Any) -> datetime | None:
    """Decode the delegating dispatcher's delegated-query instant.

    The dispatcher persisted the delegated-query row with this exact instant, so
    the background child must stamp its live turn from it rather than reading
    its own clock -- otherwise the child's first request and its scoped rebuild
    would render different ``<sent_at/>`` anchors and break its prompt-cache
    prefix on the very next turn.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("user_turn_started_at must be an ISO-8601 string when provided")
    return datetime.fromisoformat(value)


def _runtime_context_payload(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("request_context must be an object when provided")
    return value


def _require_async_job_internal_auth_marker(request_payload: dict[str, Any]) -> None:
    auth_mode = request_payload.get("background_auth_mode")
    if auth_mode != "internal_proxy":
        raise ValueError("Async jobs must declare background_auth_mode='internal_proxy'")


def _require_async_job_internal_auth(request_payload: dict[str, Any]) -> None:
    _require_async_job_internal_auth_marker(request_payload)
    if not extension_registry.internal_proxy_available():
        raise ValueError("Internal proxy authentication is unavailable for async tool/sub-agent jobs")


def _normalize_async_job_raw_args(value: Any, *, operation: str) -> str:
    if operation == "tool_async" and value == "":
        return "{}"
    return require_trimmed_str(value, "raw_args")


def _require_async_tool_policy(*, request_payload: dict[str, Any], tool_obj: Any, tool_name: str) -> None:
    if request_payload.get("tool_supports_async") is not True:
        raise ValueError(f"Async tool job for '{tool_name}' must declare tool_supports_async=True")
    current_supports_async = tool_obj.supports_async
    current_auth = validate_tool_execution_policy(
        tool_name=tool_name,
        auth=tool_obj.auth,
        supports_async=current_supports_async,
    )
    if not current_supports_async:
        raise ValueError(f"Tool '{tool_name}' no longer supports async execution")
    expected_auth = request_payload.get("tool_auth")
    if expected_auth != current_auth:
        raise ValueError(
            f"Async tool job for '{tool_name}' auth policy drifted: queued={expected_auth!r}, current={current_auth!r}"
        )
    require_connected_tool_account(tool_name, current_auth)
