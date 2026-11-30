"""Shared payload helpers for durable background completion follow-ups."""

from __future__ import annotations

from collections.abc import Mapping
import json
from typing import Any

from sqlalchemy import Select, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.migration_models import BatchJob, Conversation
from framework.knowledge.scope_policy import KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY, KnowledgeBaseScopeProjection
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_value
from framework.services.execution_contract import (
    TERMINAL_DETAIL_KEYS,
    TERMINAL_OUTCOME_BLOCKED,
    TERMINAL_OUTCOME_INCOMPLETE,
    TERMINAL_OUTCOME_USER_STOPPED,
    TERMINAL_OUTCOMES,
)
from framework.tools.result_serialization import tool_result_storage_metadata, tool_result_to_storage
from framework.utils.validation import require_non_empty_str

logger = get_logger()

BACKGROUND_FOLLOW_UP_OPERATION = "background_completion_follow_up"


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
            trigger_display or f"Background {resolved_role} {'completed' if success else 'failed'}",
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


def owned_background_source(*, source_job_id: str, user_id: str) -> Select:
    """The background job and its conversation, while its owner may still edit that conversation."""
    from framework.database._grants_mixin import _GrantsMixin

    return (
        select(
            BatchJob.status,
            BatchJob.job_metadata.label("metadata"),
            Conversation.agent_id.label("conversation_agent_id"),
            Conversation.scope_partition_key,
        )
        .join(Conversation, Conversation.id == BatchJob.job_metadata["config"]["conversation_id"].astext)
        .where(
            BatchJob.id == source_job_id,
            BatchJob.created_by_user_id == user_id,
            or_(
                Conversation.owner_user_id == user_id,
                _GrantsMixin._conversation_grant_exists(user_id=user_id, required_access_level="editor"),
            ),
        )
    )


def is_cancelled_background_result(result: Any) -> bool:
    return isinstance(result, dict) and (
        result.get("cancelled") is True
        or result.get("terminal_outcome") in {TERMINAL_OUTCOME_USER_STOPPED, TERMINAL_OUTCOME_BLOCKED}
        or result.get("error_type") == "OperationCancelled"
    )


_CANCELLED_SUB_AGENT_RESULT_GUIDANCE = (
    "This notice establishes the cancelled terminal status, not a complete inventory of earlier work. "
    "Completed tool effects may remain; cancellation does not undo them. "
    "Before reporting effects or closing the assignment, inspect this original task_id with "
    "get_agent_progress when available and reconcile its retained activity. "
    "If that activity cannot be inspected, disclose the coverage limit instead of claiming a complete "
    "effects inventory. Use recorded results and tool contracts; do not infer zero effects from a "
    "missing terminal result or an incomplete activity excerpt. "
)


def background_completion_prompt(
    *,
    role: str,
    tool_name: str,
    tool_call_id: str,
    job_id: str,
    result: Any,
    success: bool,
    recipient_task_id: str | None = None,
) -> str:
    """The hidden receipt that asks the root agent to report one finished background call."""
    incomplete = isinstance(result, dict) and result.get("terminal_outcome") == TERMINAL_OUTCOME_INCOMPLETE
    if incomplete:
        status = "incomplete"
    else:
        status = "cancelled" if is_cancelled_background_result(result) else ("completed" if success else "failed")
    result_guidance = (
        _CANCELLED_SUB_AGENT_RESULT_GUIDANCE
        if status == "cancelled" and role == "sub-agent"
        else "The tool/sub-agent output is already in conversation history. "
    )
    prompt = (
        f"A non-blocking {role} call you initiated has finished.\n"
        f"- name: {tool_name}\n"
        f"- call_id: {tool_call_id}\n"
        f"- task_id: {recipient_task_id if recipient_task_id is not None else job_id}\n"
        f"- status: {status}\n\n"
        f"{result_guidance}"
        "Incorporate this result into the ongoing conversation. "
        "Only send a user-facing message when there is a useful update or a requested deliverable; "
        "do not repeat an answer already provided. "
        "If the delegated work was one step of a larger request, continue it now "
        "(dispatch the next tool/sub-agent or produce the deliverable). "
        "Do not re-run work that already succeeded or is still running. "
        "Do not dump raw JSON."
    )
    if incomplete and role == "sub-agent":
        prompt += (
            " This attempt exhausted its execution budget; the task is NOT complete. "
            "Use message_agent with a task recipient and this task_id to continue from its saved history. "
            "Keep this task_id for subsequent messages. Verify the actual result before claiming completion."
        )
    return prompt


# The parent job id in SQL: ``async_job_id("sub_agent", conversation_id, parent_call_id)``.
_PARENT_JOB_ID_SQL = (
    "'sub_agent_xp_' || left(encode(sha256(convert_to("
    "(batch_jobs.metadata->'config'->>'conversation_id') || E'\\n'"
    " || (batch_jobs.metadata->'config'->>'parent_call_id')"
    ", 'UTF8')), 'hex'), 32)"
)


async def enqueue_cancelled_child_notice_in_session(session: AsyncSession, *, job_id: str, user_id: str) -> None:
    """Tell a still-running manager's conversation that its nested child was cancelled.

    Cancelled root children send nothing: the root itself issued the Stop. The
    source must still be owned in an editable conversation, its parent sub-agent
    must still be running, and its root must not have been Stopped.
    """
    from framework.services.outbox_handlers import HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP
    from framework.services.outbox_service import enqueue_outbox_in_session

    source = (
        await session.execute(
            owned_background_source(source_job_id=job_id, user_id=user_id)
            .add_columns(BatchJob.completed_at)
            .where(
                BatchJob.status == "cancelled",
                BatchJob.job_metadata["operation"].astext == "sub_agent_async",
                text(f"""EXISTS (
                    SELECT 1 FROM batch_jobs parent
                    WHERE parent.id = {_PARENT_JOB_ID_SQL}
                      AND parent.created_by_user_id = batch_jobs.created_by_user_id
                      AND parent.status IN ('queued', 'processing')
                      AND parent.metadata->>'tenant_id' = batch_jobs.metadata->>'tenant_id'
                      AND parent.metadata->'config'->>'conversation_id'
                          = batch_jobs.metadata->'config'->>'conversation_id'
                      AND parent.metadata->'config'->>'tool_call_id' = batch_jobs.metadata->'config'->>'parent_call_id'
                )"""),
                text("""NOT EXISTS (
                    SELECT 1 FROM conversation_runs root
                    WHERE root.conversation_id = batch_jobs.metadata->'config'->>'conversation_id'
                      AND root.root_call_id = batch_jobs.metadata->'config'->>'root_call_id'
                      AND root.user_id = batch_jobs.created_by_user_id
                      AND root.extra_metadata->'background_cancelled' = 'true'::jsonb
                )"""),
            )
        )
    ).one_or_none()
    if source is None:
        return
    job_config = source.metadata["config"]
    payload = build_background_completion_follow_up_payload(
        job_id=job_id,
        conversation_id=job_config["conversation_id"],
        role="sub-agent",
        tool_name=job_config["tool_name"],
        tool_call_id=job_config["tool_call_id"],
        success=False,
        result={
            "cancelled": True,
            "status": "cancelled",
            "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED,
            "completed_at": source.completed_at.isoformat(),
        },
        trigger_display="Background sub-agent cancelled",
        knowledge_base_scope=knowledge_base_scope_from_async_job_config(job_config),
    )
    await enqueue_outbox_in_session(session, HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, payload)


def manager_completion_notice(
    *, role: str, tool_name: str, tool_call_id: str, job_id: str, result: Any, success: bool
) -> str:
    """The injected notice a waiting manager reads; unlike the root, its history lacks the child's output."""
    from html import escape as html_escape

    from framework.prompts.system_context import data_provenance_disclosure, named_context_block

    status = "cancelled" if is_cancelled_background_result(result) else ("completed" if success else "failed")
    result_block = named_context_block(
        "background_result",
        data_provenance_disclosure(
            html_escape(json.dumps(result, ensure_ascii=False, default=str), quote=False),
            source="background task result",
        ),
        attrs={"tool_name": tool_name, "call_id": tool_call_id, "task_id": job_id, "status": status},
    )
    result_guidance = _CANCELLED_SUB_AGENT_RESULT_GUIDANCE if status == "cancelled" and role == "sub-agent" else ""
    return (
        f"A non-blocking {role} call you initiated has finished with status {status}.\n\n{result_block}\n\n"
        f"{result_guidance}"
        "Continue your assignment with this result. Do not re-run work that already succeeded."
    )
