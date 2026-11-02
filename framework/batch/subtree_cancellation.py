"""Stop a parent's background descendants durably, without touching independent work.

One durable ``subtree_cancellation`` job per Stop runs under the shared internal
job lifecycle (``run_internal_wake_job``). Each attempt fences the subtree in one
transaction, signals every live call (or leaves its Redis tombstone), then waits
a bounded time for the calls to settle. Anything unsettled or unobservable raises
``OperationCancelled`` with the ``incomplete`` outcome, which defers the job; the
next attempt fences, signals and waits again.
"""

from __future__ import annotations

from datetime import datetime
import time
from typing import TYPE_CHECKING, Any
import uuid

from pydantic import BaseModel, ConfigDict, field_validator
import sqlalchemy as sa

from framework.cancellation import OperationCancelled, deliver_call_cancellation, wait_for_call_inactive
from framework.database.connection import get_database
from framework.services.execution_contract import TERMINAL_OUTCOME_INCOMPLETE, TERMINAL_OUTCOME_USER_STOPPED
from framework.utils.conversation_stream_notifications import notify_conversation_stream_changed
from framework.utils.validation import require_non_empty_str

if TYPE_CHECKING:
    from framework.batch.job_store import BatchJobOwnership

SUBTREE_CANCELLATION_OPERATION = "subtree_cancellation"
SUBTREE_SETTLE_TIMEOUT_SECONDS = 5.0


class RootCancellationScope(BaseModel):
    """Exact persisted root authority for stopping work after its foreground run ended."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    root_call_id: str
    agent_id: str
    scope_partition_key: str | None

    @field_validator("root_call_id", "agent_id", "scope_partition_key")
    @classmethod
    def exact_identity(cls, value: str | None) -> str | None:
        if value is not None and (not value or value != value.strip()):
            raise ValueError("Cancellation scope identities must be nonempty canonical strings")
        return value


async def require_background_source_not_stopped(
    session: Any, *, conversation_id: str, root_call_id: str | None, user_id: str
) -> None:
    """A late notification from a Stopped root's subtree must not wake the conversation."""
    if root_call_id is None:
        return
    stopped = await session.scalar(
        sa.text("""
        SELECT extra_metadata->'background_cancelled' = 'true'::jsonb FROM conversation_runs
        WHERE conversation_id = :conversation_id AND root_call_id = :root_call_id AND user_id = :user_id
        FOR SHARE
    """),
        {"conversation_id": conversation_id, "root_call_id": root_call_id, "user_id": user_id},
    )
    if stopped:
        raise OperationCancelled(root_call_id, terminal_outcome=TERMINAL_OUTCOME_USER_STOPPED)


async def enqueue_subtree_cancellation_job_in_session(
    session: Any,
    *,
    tenant_id: str,
    user_id: str,
    conversation_id: str,
    parent_call_id: str,
    root_scope: RootCancellationScope | None = None,
) -> tuple[str, dict[str, Any]]:
    """Commit a Stop intent with the caller's transaction; returns the job id and its dispatch payload."""
    from framework.batch.job_store import JobMetadata, create_job_in_session

    if root_scope is not None and root_scope.root_call_id != parent_call_id:
        raise ValueError("Root cancellation scope must match its exact parent handle")
    config = {
        "background_auth_mode": "internal_proxy",
        "conversation_id": require_non_empty_str(conversation_id, "conversation_id"),
        "parent_call_id": require_non_empty_str(parent_call_id, "parent_call_id"),
        "root_scope": root_scope.model_dump() if root_scope is not None else None,
    }
    job_id = f"subtree_cancel_{uuid.uuid4().hex}"
    await create_job_in_session(
        session,
        job_id=job_id,
        user_id=require_non_empty_str(user_id, "user_id"),
        items=[],
        metadata=JobMetadata(operation=SUBTREE_CANCELLATION_OPERATION, tenant_id=tenant_id, config=config),
    )
    return job_id, {"operation": SUBTREE_CANCELLATION_OPERATION, **config}


def schedule_subtree_cancellation(
    job_id: str, request_payload: dict[str, Any], *, tenant_id: str, user_id: str
) -> None:
    """Low-latency post-commit start; the batch worker recovers the queued job if this is lost."""
    from framework.batch.processor import process_async_job
    from framework.utils.async_tasks import fire_and_forget

    fire_and_forget(
        process_async_job(job_id, request_payload=request_payload, tenant_id=tenant_id, user_id=user_id),
        description="subtree_cancellation.dispatch",
    )


# Execution edges come from request rows and owned background jobs. A background
# job's id (``async_job_id``: role prefix + its request row id) is also its
# cancellation handle; a root-wake delivery registers as ``batch_<job id>``.
# Deliveries are the root-wake jobs a Stopped root's descendants already queued;
# #1731's follow-up job records its caller in its config, not as the job owner.
_SUBTREE_SQL = """
    WITH RECURSIVE edges AS (
        SELECT part.call_id, part.parent_call_id FROM conversation_parts part
        WHERE part.conversation_id = :conversation_id
          AND part.part_type IN ('sub_agent_request', 'tool_request')
          AND NOT EXISTS (
              SELECT 1 FROM batch_jobs foreign_job
              WHERE foreign_job.id IN ('sub_agent_' || part.id, 'tool_' || part.id)
                AND (foreign_job.created_by_user_id IS DISTINCT FROM :user_id
                     OR foreign_job.metadata->>'tenant_id' IS DISTINCT FROM :tenant_id)
          )
        UNION
        SELECT metadata->'config'->>'tool_call_id', metadata->'config'->>'parent_call_id'
        FROM batch_jobs
        WHERE metadata->'config'->>'conversation_id' = :conversation_id
          AND created_by_user_id = :user_id AND metadata->>'tenant_id' = :tenant_id
          AND metadata->>'operation' IN ('sub_agent_async', 'tool_async')
    ), execution_descendants AS (
        SELECT call_id FROM edges WHERE parent_call_id = :parent_call_id
        UNION
        SELECT edge.call_id FROM edges edge JOIN execution_descendants parent ON edge.parent_call_id = parent.call_id
    ), descendants AS (
        SELECT id, id AS call_id, status, completed_at FROM batch_jobs
        WHERE metadata->'config'->>'conversation_id' = :conversation_id
          AND metadata->'config'->>'tool_call_id' IN (SELECT call_id FROM execution_descendants)
          AND created_by_user_id = :user_id AND metadata->>'tenant_id' = :tenant_id
          AND metadata->>'operation' IN ('sub_agent_async', 'tool_async')
    ), deliveries AS (
        SELECT id, 'batch_' || id AS call_id, status, completed_at FROM batch_jobs
        WHERE :root_scoped AND metadata->>'tenant_id' = :tenant_id
          AND metadata->'config'->>'conversation_id' = :conversation_id
          AND metadata->'config'->>'child_job_id' IN (SELECT id FROM descendants)
          AND ((metadata->>'operation' = 'child_message_wake' AND created_by_user_id = :user_id)
            OR (metadata->>'operation' = 'background_completion_follow_up' AND created_by_user_id IS NULL
                AND metadata->'config'->>'user_id' = :user_id))
    )
"""

# Rows this Stop already fenced on an earlier attempt are re-signalled and re-awaited;
# rows cancelled before the Stop began are history and are left alone.
_STOPPED_SINCE = """
    UNION SELECT call_id FROM descendants WHERE status = 'cancelled' AND completed_at >= :since
    UNION SELECT call_id FROM deliveries WHERE status = 'cancelled' AND completed_at >= :since
    UNION SELECT call_id FROM conversation_parts
    WHERE conversation_id = :conversation_id AND call_id IN (SELECT call_id FROM execution_descendants)
      AND part_type IN ('sub_agent_request', 'tool_request') AND status = 'cancelled'
      AND completed_at >= CAST(:since AS timestamptz) AT TIME ZONE 'UTC'
"""

_FENCE_SQL = (
    _SUBTREE_SQL
    + """, cancelled AS (
        UPDATE batch_jobs SET status = 'cancelled', error = :reason,
            completed_at = CURRENT_TIMESTAMP, processed_items = total_items,
            claim_token = NULL, claim_started_at = NULL, lease_expires_at = NULL,
            heartbeat_at = NULL, abandonment_reason = 'cancelled'
        WHERE id IN (SELECT id FROM descendants UNION SELECT id FROM deliveries)
          AND status IN ('queued', 'processing')
        RETURNING id
    ), cancelled_items AS (
        UPDATE batch_job_items SET status = 'cancelled', error = :reason, processed_at = CURRENT_TIMESTAMP
        WHERE job_id IN (SELECT id FROM cancelled) AND status IN ('pending', 'processing')
    ), cancelled_parts AS (
        UPDATE conversation_parts SET status = 'cancelled', completed_at = CURRENT_TIMESTAMP
        WHERE conversation_id = :conversation_id AND call_id IN (SELECT call_id FROM execution_descendants)
          AND part_type IN ('sub_agent_request', 'tool_request') AND status IN ('queued', 'running')
        RETURNING id
    ), changed_conversation AS (
        UPDATE conversations SET append_seq = append_seq + 1, structural_version = structural_version + 1
        WHERE id = :conversation_id
          AND (EXISTS (SELECT 1 FROM cancelled) OR EXISTS (SELECT 1 FROM cancelled_parts))
    )
    SELECT call_id FROM descendants WHERE status IN ('queued', 'processing')
    UNION SELECT call_id FROM deliveries WHERE status IN ('queued', 'processing')
    UNION SELECT call_id FROM conversation_parts
    WHERE conversation_id = :conversation_id AND call_id IN (SELECT call_id FROM execution_descendants)
      AND part_type IN ('sub_agent_request', 'tool_request') AND status IN ('queued', 'running')
"""
    + _STOPPED_SINCE
)

_SURVIVORS_SQL = (
    _SUBTREE_SQL
    + """
    SELECT EXISTS (SELECT 1 FROM descendants WHERE status IN ('queued', 'processing'))
        OR EXISTS (SELECT 1 FROM deliveries WHERE status IN ('queued', 'processing'))
        OR EXISTS (
            SELECT 1 FROM conversation_parts WHERE conversation_id = :conversation_id
              AND call_id IN (SELECT call_id FROM execution_descendants)
              AND part_type IN ('sub_agent_request', 'tool_request') AND status IN ('queued', 'running')
        )
"""
)


async def _fence_subtree(params: dict[str, Any], root_scope: RootCancellationScope | None) -> list[str]:
    """Cancel every owned descendant row in one transaction; return the calls to signal."""
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        if root_scope is not None:
            # Late root notifications check this flag under FOR SHARE, so they
            # serialize behind the fence and observe it once it commits.
            fenced = await session.execute(
                sa.text("""
                UPDATE conversation_runs run SET extra_metadata =
                    jsonb_set(run.extra_metadata, '{background_cancelled}', 'true'::jsonb)
                FROM conversations conversation
                WHERE conversation.id = run.conversation_id
                  AND run.conversation_id = :conversation_id AND run.root_call_id = :root_call_id
                  AND run.user_id = :user_id AND run.extra_metadata->>'agent_id' = :agent_id
                  AND conversation.agent_id = :agent_id
                  AND conversation.scope_partition_key IS NOT DISTINCT FROM CAST(:scope_partition_key AS text)
                  AND run.status IN ('completed', 'failed', 'cancelled')
                RETURNING run.id
            """),
                params,
            )
            if fenced.first() is None:
                raise PermissionError("Background cancellation no longer matches its owned terminal root")
        return list((await session.execute(sa.text(_FENCE_SQL), params)).scalars())


def _subtree_params(
    *,
    conversation_id: str,
    parent_call_id: str,
    tenant_id: str,
    user_id: str,
    root_scope: RootCancellationScope | None,
    since: datetime,
) -> dict[str, Any]:
    return {
        "conversation_id": conversation_id,
        "parent_call_id": parent_call_id,
        "tenant_id": tenant_id,
        "user_id": user_id,
        "root_scoped": root_scope is not None,
        "reason": "User stopped background work" if root_scope is not None else "Parent sub-agent stopped or failed",
        "since": since,
        **(root_scope.model_dump() if root_scope is not None else {}),
    }


async def cancel_background_descendants(
    *,
    conversation_id: str,
    parent_call_id: str,
    tenant_id: str,
    user_id: str,
    since: datetime,
    root_scope: RootCancellationScope | None = None,
) -> None:
    """One attempt of the Stop that began at ``since``; raises ``OperationCancelled(incomplete)`` until settled."""
    params = _subtree_params(
        conversation_id=conversation_id,
        parent_call_id=parent_call_id,
        tenant_id=tenant_id,
        user_id=user_id,
        root_scope=root_scope,
        since=since,
    )
    call_ids = await _fence_subtree(params, root_scope)
    for call_id in call_ids:
        if not await deliver_call_cancellation(call_id, tenant=tenant_id, user_id=user_id):
            raise OperationCancelled(call_id, terminal_outcome=TERMINAL_OUTCOME_INCOMPLETE)
    if call_ids:
        await notify_conversation_stream_changed(conversation_id, tenant_id=tenant_id)

    deadline = time.monotonic() + SUBTREE_SETTLE_TIMEOUT_SECONDS
    for call_id in call_ids:
        remaining = max(0.0, deadline - time.monotonic())
        if not await wait_for_call_inactive(call_id, timeout=remaining, require_visibility=True):
            raise OperationCancelled(call_id, terminal_outcome=TERMINAL_OUTCOME_INCOMPLETE)

    db = await get_database()
    async with db.async_session_factory() as session:
        survivors = await session.scalar(sa.text(_SURVIVORS_SQL), params)
    if survivors:
        raise OperationCancelled(parent_call_id, terminal_outcome=TERMINAL_OUTCOME_INCOMPLETE)


async def subtree_cancellation_started_at(job_id: str) -> datetime:
    db = await get_database()
    async with db.async_session_factory() as session:
        created_at = await session.scalar(sa.text("SELECT created_at FROM batch_jobs WHERE id=:id"), {"id": job_id})
    if created_at is None:
        raise ValueError(f"Subtree cancellation job is missing: {job_id}")
    return created_at


async def subtree_stopped_since(
    *,
    conversation_id: str,
    parent_call_id: str,
    tenant_id: str,
    user_id: str,
    since: datetime,
    root_scope: RootCancellationScope | None = None,
) -> bool:
    """Whether the Stop that began at ``since`` cancelled any descendant (no event for an empty subtree)."""
    params = _subtree_params(
        conversation_id=conversation_id,
        parent_call_id=parent_call_id,
        tenant_id=tenant_id,
        user_id=user_id,
        root_scope=root_scope,
        since=since,
    )
    db = await get_database()
    async with db.async_session_factory() as session:
        stopped = await session.execute(
            sa.text(_SUBTREE_SQL + "SELECT NULL AS call_id WHERE false" + _STOPPED_SINCE + " LIMIT 1"), params
        )
        return stopped.first() is not None


async def process_subtree_cancellation_job(
    *, job_id: str, request_payload: dict[str, Any], tenant_id: str, user_id: str
) -> None:
    from framework.batch.internal_wake_jobs import run_internal_wake_job

    conversation_id = require_non_empty_str(request_payload.get("conversation_id"), "conversation_id")
    parent_call_id = require_non_empty_str(request_payload.get("parent_call_id"), "parent_call_id")
    raw_scope = request_payload.get("root_scope")
    root_scope = RootCancellationScope.model_validate(raw_scope) if raw_scope is not None else None

    since = await subtree_cancellation_started_at(job_id)

    async def work(_ownership: BatchJobOwnership) -> str:
        await cancel_background_descendants(
            conversation_id=conversation_id,
            parent_call_id=parent_call_id,
            tenant_id=tenant_id,
            user_id=user_id,
            since=since,
            root_scope=root_scope,
        )
        return "completed"

    await run_internal_wake_job(
        job_id=job_id, tenant_id=tenant_id, user_id=user_id, role="Subtree cancellation", work=work
    )


__all__ = [
    "SUBTREE_CANCELLATION_OPERATION",
    "RootCancellationScope",
    "cancel_background_descendants",
    "schedule_subtree_cancellation",
    "enqueue_subtree_cancellation_job_in_session",
    "process_subtree_cancellation_job",
    "require_background_source_not_stopped",
    "subtree_cancellation_started_at",
    "subtree_stopped_since",
]
