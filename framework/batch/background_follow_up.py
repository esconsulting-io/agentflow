"""Shared payload helpers for durable background completion follow-ups."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from framework.knowledge.scope_policy import KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY, KnowledgeBaseScopeProjection
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_value
from framework.services.execution_contract import TERMINAL_DETAIL_KEYS, TERMINAL_OUTCOMES
from framework.tools.result_serialization import tool_result_storage_metadata, tool_result_to_storage
from framework.utils.validation import require_non_empty_str

logger = get_logger()


def background_follow_up_seed_part_id(job_id: str) -> str:
    return f"msg_bg_{require_non_empty_str(job_id, 'job_id')}"


def background_follow_up_call_id(job_id: str) -> str:
    return f"agent_bg_follow_up_{require_non_empty_str(job_id, 'job_id')}"


def background_result_output_data(result: Any) -> dict[str, Any] | None:
    return tool_result_to_storage(result)


def background_result_extra_metadata(result: Any) -> dict[str, Any] | None:
    """Lift a contract terminal outcome from a background result body into part metadata.

    Result bodies are tool-controlled, so a non-contract ``terminal_outcome``
    value is ignored rather than raised: the event/part metadata channel is the
    validated contract surface, and a stray key in a tool's own payload must
    not strand job finalization or stale-job recovery.
    """
    metadata = tool_result_storage_metadata(result)
    if not isinstance(result, dict):
        return metadata or None
    raw_terminal_outcome = result.get("terminal_outcome")
    if raw_terminal_outcome is None:
        return metadata or None
    if not isinstance(raw_terminal_outcome, str) or raw_terminal_outcome not in TERMINAL_OUTCOMES:
        logger.warning(
            "Ignoring non-contract terminal_outcome in background result body",
            data={"terminal_outcome": redact_value(raw_terminal_outcome)},
        )
        return metadata or None
    return {
        **metadata,
        "terminal_outcome": raw_terminal_outcome,
        **{key: result[key] for key in TERMINAL_DETAIL_KEYS if key in result},
    }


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
    knowledge_base_scope: KnowledgeBaseScopeProjection | None = None,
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
    if knowledge_base_scope is not None:
        payload[KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY] = knowledge_base_scope.to_payload()
    return payload


def knowledge_base_scope_from_async_job_config(config: Mapping[str, Any]) -> KnowledgeBaseScopeProjection | None:
    """Restore the KB authority carried by a sub-agent or tool job snapshot."""

    for field_name in ("request_context", "tool_runtime"):
        snapshot = config.get(field_name)
        if not isinstance(snapshot, Mapping):
            continue
        raw_scope = snapshot.get(KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY)
        if raw_scope is not None:
            return KnowledgeBaseScopeProjection.from_payload(raw_scope)
    return None
