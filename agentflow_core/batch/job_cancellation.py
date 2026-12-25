"""Cancel a job and record its completion before signalling descendants."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa

from agentflow_core.batch.background_follow_up import enqueue_cancelled_child_notice_in_session
from agentflow_core.batch.job_store import (
    _BACKGROUND_COMPLETION_ROLES_BY_OPERATION,
    validate_async_job_access,
)
from agentflow_core.batch.subtree_cancellation import (
    enqueue_subtree_cancellation_job_in_session,
    schedule_subtree_cancellation,
)
from agentflow_core.database.connection import get_database, require_resolved_tenant_name
from agentflow_core.database.job_control.job_identity import (
    sub_agent_async_job_id,
)
from agentflow_core.execution.completion_callback import enqueue_batch_completion
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution_contract import (
    build_execution_part_id,
)
from agentflow_core.knowledge.source_job_failure import fail_source_job_in_session
from agentflow_core.utils.db_session import write_scope
from agentflow_core.utils.validation import require_trimmed_str

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def mark_cancelled_in_session(session: Any, job_id: str, reason: str | None = None) -> bool:
    """Cancel a job and its unfinished items inside the caller's transaction.

    A cancelled background sub-agent's subtree Stop commits with it; the batch worker dispatches it.
    """
    cancelled, _subtree_stop = await _mark_cancelled_with_cascade_in_session(session, job_id, reason)
    return cancelled


async def _mark_cancelled_with_cascade_in_session(
    session: Any, job_id: str, reason: str | None
) -> tuple[bool, tuple[str, dict[str, Any], str, str] | None]:

    now = datetime.now(timezone.utc)
    cancel_reason = reason or "Operation cancelled by user request"
    status_result = await session.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET status = 'cancelled',
                error = :error,
                completed_at = :now,
                claim_token = NULL,
                claim_owner_id = NULL,
                claim_started_at = NULL,
                lease_expires_at = NULL,
                heartbeat_at = NULL,
                provider_poll_token = NULL,
                provider_poll_started_at = NULL,
                provider_poll_owner_id = NULL,
                provider_poll_lease_expires_at = NULL,
                provider_poll_heartbeat_at = NULL,
                abandonment_reason = 'cancelled'
            WHERE id = :job_id
              AND status IN ('queued', 'processing', 'submitted')
              AND COALESCE(operation, '') NOT IN ('kb_purge', 'kb_object_purge', 'kb_legacy_extraction')
            RETURNING metadata, created_by_user_id
            """
        ),
        {"job_id": job_id, "error": cancel_reason, "now": now},
    )
    cancelled = status_result.first()
    if cancelled is None:
        return False, None

    await enqueue_batch_completion(session, job_id, cancelled.metadata, "cancelled")

    await fail_source_job_in_session(session, job_id=job_id, error_message=cancel_reason)

    await session.execute(
        sa.text(
            """
            UPDATE batch_job_items
            SET status = 'cancelled',
                error = :error,
                processed_at = :now
            WHERE job_id = :job_id
              AND status IN ('pending', 'processing')
            """
        ),
        {"job_id": job_id, "error": cancel_reason, "now": now},
    )

    processed_result = await session.execute(
        sa.text(
            """
            SELECT COUNT(*) AS processed_count
            FROM batch_job_items
            WHERE job_id = :job_id
              AND status <> 'pending'
            """
        ),
        {"job_id": job_id},
    )
    processed_count = int(processed_result.scalar() or 0)

    await session.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET processed_items = :processed
            WHERE id = :job_id
            """
        ),
        {"job_id": job_id, "processed": processed_count},
    )
    subtree_stop = await _cancel_background_source_in_session(
        session, job_id=job_id, metadata=cancelled.metadata, user_id=cancelled.created_by_user_id
    )
    return True, subtree_stop


async def mark_cancelled(job_id: str, reason: str | None = None, *, session: AsyncSession | None = None) -> bool:
    """Mark job cancelled and cancel any pending items; a cancelled sub-agent's descendants stop with it.

    A joined caller's subtree Stop commits with the caller and the batch worker dispatches it.
    """
    joined = session is not None
    db = await get_database()
    async with write_scope(db, session) as session:
        cancelled, subtree_stop = await _mark_cancelled_with_cascade_in_session(session, job_id, reason)
    if subtree_stop is not None and not joined:
        subtree_job_id, request_payload, tenant_id, user_id = subtree_stop
        schedule_subtree_cancellation(subtree_job_id, request_payload, tenant_id=tenant_id, user_id=user_id)
    return cancelled


async def cancel_processing_sub_agent(
    job_id: str, user_id: str, *, session: AsyncSession | None = None
) -> tuple[str, bool]:
    """Durably cancel an owned sub-agent job before its runtime signal is sent; see ``mark_cancelled`` on joining."""

    joined = session is not None
    db = await get_database()
    subtree_stop = None
    async with write_scope(db, session) as session:
        row = (
            (
                await session.execute(
                    sa.text(
                        """
                        SELECT id, status, metadata, created_by_user_id
                        FROM batch_jobs WHERE id=:job_id FOR UPDATE
                        """
                    ),
                    {"job_id": job_id},
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise LookupError(f"Background task '{job_id}' not found")

        job = dict(row)
        metadata = validate_async_job_access(
            job,
            user_id,
            required_operation="sub_agent_async",
            required_config_fields=("conversation_id", "tool_call_id", "tool_name"),
        )
        status = str(row["status"] or "")
        if status in {"cancelled", "completed", "failed"}:
            return status, False
        if status not in {"queued", "processing"}:
            raise ValueError(f"Background task cannot be cancelled from state '{status}'")

        config = metadata["config"]
        conversation_id = config["conversation_id"]
        call_id = config["tool_call_id"]
        if job_id != sub_agent_async_job_id(conversation_id, call_id):
            raise ValueError("Background task does not match its tenant-scoped sub-agent request")

        conversation = await session.scalar(
            sa.text("SELECT id FROM conversations WHERE id=:id FOR UPDATE"), {"id": conversation_id}
        )
        request = (
            (
                await session.execute(
                    sa.text(
                        """
                        SELECT conversation_id, call_id, parent_call_id, root_call_id, tool_name, part_type
                        FROM conversation_parts WHERE id=:id FOR UPDATE
                        """
                    ),
                    {"id": build_execution_part_id(conversation_id, call_id)},
                )
            )
            .mappings()
            .one_or_none()
        )
        if conversation is None or request is None:
            raise ValueError("Background task has no persisted sub-agent request")
        if (
            request["conversation_id"] != conversation_id
            or request["call_id"] != call_id
            or request["root_call_id"] != (call_id if config.get("root_call_id") is None else config["root_call_id"])
            or request["parent_call_id"] != config.get("parent_call_id")
            or request["tool_name"] != config["tool_name"]
            or request["part_type"] != "sub_agent_request"
        ):
            raise ValueError("Background task does not match its persisted sub-agent request")

        cancelled, subtree_stop = await _mark_cancelled_with_cascade_in_session(
            session, job_id, "Operation cancelled by user request"
        )
        if not cancelled:
            raise ValueError("Background task changed state while it was being cancelled")

    if subtree_stop is not None and not joined:
        subtree_job_id, request_payload, tenant_id, subtree_user_id = subtree_stop
        schedule_subtree_cancellation(subtree_job_id, request_payload, tenant_id=tenant_id, user_id=subtree_user_id)
    return "cancelled", status == "processing"


async def _cancel_background_source_in_session(
    session: Any, *, job_id: str, metadata: dict[str, Any], user_id: str | None
) -> tuple[str, dict[str, Any], str, str] | None:
    """Settle a cancelled background job's request row and queue its descendants' Stop.

    No worker may remain to finalize a job cancelled here, so this transaction
    commits its terminal row, its subtree Stop and a surviving manager's notice.
    """
    operation = metadata.get("operation")
    if operation not in _BACKGROUND_COMPLETION_ROLES_BY_OPERATION:
        return None
    config = metadata["config"]
    conversation_id = config.get("conversation_id")
    if conversation_id is None:
        return None
    completed_at = await ExecutionService.complete_cancelled_job_in_session(
        session, job_id=job_id, user_id=user_id, metadata=metadata, conversation_id=conversation_id
    )
    if operation != "sub_agent_async":
        return None
    owner = require_trimmed_str(user_id, "background job owner")
    tenant_id = require_resolved_tenant_name()
    if completed_at is not None:
        await enqueue_cancelled_child_notice_in_session(session, job_id=job_id, user_id=owner)
    parent_call_id = config["tool_call_id"]
    if config.get("delegation_task_id") is not None:
        parent_call_id = await session.scalar(
            sa.text("""SELECT metadata->'config'->>'tool_call_id' FROM batch_jobs
                WHERE id=:task_id AND created_by_user_id=:user_id
                  AND metadata->'config'->>'conversation_id'=:conversation_id"""),
            {
                "task_id": config["delegation_task_id"],
                "user_id": owner,
                "conversation_id": conversation_id,
            },
        )
        if parent_call_id is None:
            raise ValueError("Cancelled delegated conversation address is missing")
    subtree_job_id, request_payload = await enqueue_subtree_cancellation_job_in_session(
        session,
        tenant_id=tenant_id,
        user_id=owner,
        conversation_id=conversation_id,
        parent_call_id=parent_call_id,
    )
    return subtree_job_id, request_payload, tenant_id, owner
