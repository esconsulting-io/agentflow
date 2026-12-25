"""Steps of a background tool or sub-agent job's lifecycle that need no worker-processor state."""

from __future__ import annotations

import contextlib
from typing import Any

from agentflow_core.batch.background_follow_up import enqueue_cancelled_child_notice_in_session
from agentflow_core.batch.subtree_cancellation import enqueue_subtree_cancellation_job_in_session
from agentflow_core.context.tool_context import get_user_id
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.validation import require_trimmed_str

logger = get_logger()


async def _close_runner_quietly(runner: Any) -> None:
    """Close a background runner that may never have started; close failures are not the job's outcome."""
    with contextlib.suppress(Exception):
        if hasattr(runner, "aclose"):
            await runner.aclose()


def _log_background_finalize_failure(
    *, role: str, job_id: str, conversation_id: str, tool_call_id: str, exc: BaseException
) -> None:
    logger.error(
        f"Failed to finalize background {role} job",
        data={
            "job_id": job_id,
            "conversation_id": conversation_id,
            "tool_call_id": tool_call_id,
            "error": str(exc),
        },
        event="background_job.finalize_failed",
    )


async def _background_display_label(
    db: Any, request_part_id: str, *, role: str, job_id: str, tool_call_id: str
) -> str | None:
    """The request part's display label for the follow-up trigger, or ``None`` when it cannot be read."""
    display_label = None
    try:
        request_part = await ConversationPartReadStore(db).get_conversation_part(request_part_id)
        if request_part:
            display_metadata = request_part.display_metadata or {}
            display_label = display_metadata.get("label") or display_metadata.get("display_name")
    except Exception as exc:  # noqa: BLE001 - display label lookup must not block durable follow-up enqueue
        logger.warning(
            f"Failed to load display metadata for background {role} follow-up",
            data={"job_id": job_id, "tool_call_id": tool_call_id, "error": str(exc)},
            event="background_job.display_metadata_load_failed",
            exc_info=True,
        )
    return display_label


async def _enqueue_unfinished_manager_subtree_stop(
    session: Any, *, job_id: str, conversation_id: str, tool_call_id: str, is_cancelled: bool
) -> tuple[str, dict[str, Any], str, str]:
    """Enqueue the stop of a failed or cancelled sub-agent's own background work; returns what to schedule."""
    # A manager that did not complete must not leave its own background work running.
    tenant_id = require_trimmed_str(get_current_tenant(), "tenant_id")
    user_id = require_trimmed_str(get_user_id(), "user_id")
    if is_cancelled:
        await enqueue_cancelled_child_notice_in_session(session, job_id=job_id, user_id=user_id)
    subtree_job_id, subtree_payload = await enqueue_subtree_cancellation_job_in_session(
        session,
        tenant_id=tenant_id,
        user_id=user_id,
        conversation_id=conversation_id,
        parent_call_id=tool_call_id,
    )
    return subtree_job_id, subtree_payload, tenant_id, user_id
