# pyright: reportCallIssue=false, reportArgumentType=false, reportOptionalMemberAccess=false
"""
Batch job store for LLM operations.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from typing import Any

import sqlalchemy as sa

from framework.batch.background_follow_up import (
    background_result_extra_metadata,
    background_result_output_data,
    build_background_completion_follow_up_payload,
)
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.services.execution_contract import TERMINAL_OUTCOME_USER_STOPPED, is_execution_request_part_type
from framework.services.execution_service import ExecutionService
from framework.services.outbox_handlers import HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP
from framework.services.outbox_service import enqueue_outbox_in_session, schedule_outbox_apply
from framework.utils.conversation_stream_notifications import notify_conversation_stream_changed

logger = get_logger()
ASYNC_JOB_OPERATIONS = {
    "child_message_wake",
    "sub_agent_async",
    "tool_async",
    "goal_check_now",
    "goal_continuation_follow_up",
    "goal_progress_follow_up",
    "goal_start_follow_up",
    "goal_checkpoint_after_run",
    "goal_system_recheck",
}
ASYNC_JOB_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
ASYNC_JOB_RUNNING_STATUSES = frozenset({"queued", "processing"})
SELF_MANAGED_JOB_MARKER = "request_task"
JOB_ITEM_WRITE_CHUNK_SIZE = 1000
STALE_ASYNC_RECOVERY_BATCH_SIZE = 100
_BACKGROUND_COMPLETION_ROLES_BY_OPERATION = {
    "sub_agent_async": "sub-agent",
    "tool_async": "tool",
}


def _sql_string_set(values: Iterable[str]) -> str:
    return "(" + ", ".join(f"'{value}'" for value in sorted(values)) + ")"


_ASYNC_JOB_OPERATIONS_SQL = _sql_string_set(ASYNC_JOB_OPERATIONS)


def _chunked(items: list[Any], size: int) -> Iterable[list[Any]]:
    for index in range(0, len(items), size):
        yield items[index : index + size]


@dataclass(frozen=True)
class JobMetadata:
    """Lightweight wrapper for metadata stored with each job."""

    operation: str | None = None
    config: dict[str, Any] | None = None
    tenant_id: str | None = None
    idempotency_key: str | None = None
    retry_of_job_id: str | None = None
    retry_item_indexes: list[int] | None = None

    def to_json(self) -> str:
        payload = {
            "operation": self.operation,
            "config": self.config or {},
            "tenant_id": self.tenant_id,
            "idempotency_key": self.idempotency_key,
        }
        if self.retry_of_job_id is not None:
            payload["retry_of_job_id"] = self.retry_of_job_id
        if self.retry_item_indexes is not None:
            payload["retry_item_indexes"] = self.retry_item_indexes
        return json.dumps(payload)


@dataclass(frozen=True)
class PendingJobItem:
    """One resumable batch item row that still needs worker execution."""

    index: int
    data: dict[str, Any]


@dataclass(frozen=True)
class _StaleAsyncRecoveryCandidate:
    """Parsed stale job plus its persisted item state for one recovery batch."""

    job_id: str
    total_items: int
    started_at: datetime
    metadata: dict[str, Any]
    config: dict[str, Any]
    item_rows: list[Any]
    status: str | None
    error: str | None


def parse_job_metadata(job: dict[str, Any]) -> dict[str, Any]:
    """Parse persisted job metadata into a dict."""
    metadata = job.get("metadata")
    if isinstance(metadata, str):
        metadata = json.loads(metadata)
    if not isinstance(metadata, dict):
        raise ValueError("Job metadata is missing or invalid.")
    return metadata


SUB_AGENT_ASYNC_JOB_ID_PREFIX = "sub_agent"
TOOL_ASYNC_JOB_ID_PREFIX = "tool"


def async_job_id(job_id_prefix: str, tool_call_id: str) -> str:
    """Compose the deterministic background job id for a non-blocking dispatch.

    The job id is derived purely from the dispatch role prefix and the
    originating ``tool_call_id`` so the dispatcher, the resume path, and a
    running child (which knows its own ``call_id``) all resolve the same row
    without a lookup table.
    """
    return f"{job_id_prefix}_{tool_call_id}"


def sub_agent_async_job_id(tool_call_id: str) -> str:
    """Resolve a running sub-agent's own background job id from its call id."""
    return async_job_id(SUB_AGENT_ASYNC_JOB_ID_PREFIX, tool_call_id)


def public_async_job_status(value: Any, *, default: str = "unknown") -> str:
    """Return the public async-job status label used by agent-facing APIs."""
    status = str(value or default)
    if status == "processing":
        return "running"
    return status


def is_terminal_async_job_status(value: Any) -> bool:
    return str(value or "") in ASYNC_JOB_TERMINAL_STATUSES


def is_running_async_job_status(value: Any) -> bool:
    return str(value or "") in ASYNC_JOB_RUNNING_STATUSES


def validate_async_job_access(
    job: dict[str, Any],
    current_user_id: str | None,
    *,
    required_operation: str | None = None,
    expected_agent_id: str | None = None,
    expected_conversation_id: str | None = None,
    required_config_fields: Iterable[str] = (),
) -> dict[str, Any]:
    """Validate that a job is a supported async task visible to the current user.

    Pass ``expected_agent_id`` for the parent-side direction (the dispatching
    agent owns the job and must match ``config.agent_id``). For the child-side
    direction the running sub-agent legitimately is *not* the job's
    ``config.agent_id`` (that is the parent that delegated it) — those callers
    omit ``expected_agent_id`` and prove ownership another way (by deriving the
    job id from their own ``call_id``), relying on the conversation + operation
    checks here.
    """
    metadata = parse_job_metadata(job)
    operation = metadata.get("operation")
    if operation not in ASYNC_JOB_OPERATIONS:
        raise ValueError(f"Job is not a supported background async run (operation={operation!r}).")
    if required_operation is not None and operation != required_operation:
        raise ValueError(f"Background task is not a {required_operation!r} run (operation={operation!r}).")

    owner_id = job.get("created_by_user_id")
    if current_user_id and owner_id and owner_id != current_user_id:
        raise PermissionError("Background task does not belong to the current user.")
    config = metadata.get("config") if isinstance(metadata.get("config"), dict) else {}
    for field_name in required_config_fields:
        value = config.get(field_name)
        if not isinstance(value, str) or not value or value != value.strip():
            raise PermissionError(f"Background task is missing required metadata: {field_name}.")
    job_agent_id = config.get("agent_id")
    if expected_agent_id and (
        not isinstance(job_agent_id, str) or not job_agent_id or job_agent_id != expected_agent_id
    ):
        raise PermissionError("Background task does not belong to the current agent.")
    job_conversation_id = config.get("conversation_id")
    if expected_conversation_id and (
        not isinstance(job_conversation_id, str)
        or not job_conversation_id
        or job_conversation_id != expected_conversation_id
    ):
        raise PermissionError("Background task does not belong to the current conversation.")
    return metadata


async def create_job(
    job_id: str,
    user_id: str | None,
    items: Iterable[dict[str, Any]],
    metadata: JobMetadata,
    *,
    status_at_creation: str = "queued",
    run_after: datetime | None = None,
) -> dict[str, Any] | None:
    """Insert a job row and associated items as an upsert.

    Returns the pre-existing job's status row when ``job_id`` was already
    present (no new row written, items untouched), or ``None`` when this call
    created the job. Lets callers detect a re-dispatch of the same logical job
    without a separate ``get_status`` round trip.
    """
    if status_at_creation not in {"queued", "processing"}:
        raise ValueError(f"Unsupported batch job creation status: {status_at_creation!r}")

    db = await get_database()
    async with db.async_session_factory() as session:
        try:
            existing = await create_job_in_session(
                session,
                job_id=job_id,
                user_id=user_id,
                items=items,
                metadata=metadata,
                status_at_creation=status_at_creation,
                run_after=run_after,
            )
            await session.commit()
            return existing
        except Exception:
            await session.rollback()
            raise


async def create_job_in_session(
    session: Any,
    *,
    job_id: str,
    user_id: str | None,
    items: Iterable[dict[str, Any]],
    metadata: JobMetadata,
    status_at_creation: str = "queued",
    run_after: datetime | None = None,
) -> dict[str, Any] | None:
    """Insert a job row using the caller's transaction."""
    if status_at_creation not in {"queued", "processing"}:
        raise ValueError(f"Unsupported batch job creation status: {status_at_creation!r}")

    item_list = list(items)
    now = datetime.now(timezone.utc)
    started_at = now if status_at_creation == "processing" else None
    metadata_payload = json.loads(metadata.to_json())
    if status_at_creation == "processing":
        metadata_payload["processing_lease_at"] = now.isoformat()
    metadata_json = json.dumps(metadata_payload)

    inserted = await session.execute(
        sa.text(
            """
            INSERT INTO batch_jobs (
                id,
                created_by_user_id,
                status,
                total_items,
                processed_items,
                metadata,
                created_at,
                run_after,
                started_at
            ) VALUES (
                :job_id,
                :user_id,
                :status,
                :total,
                0,
                :metadata,
                :created,
                :run_after,
                :started_at
            )
            ON CONFLICT (id) DO NOTHING
            RETURNING id
            """
        ),
        {
            "job_id": job_id,
            "user_id": user_id,
            "status": status_at_creation,
            "total": len(item_list),
            "metadata": metadata_json,
            "created": now,
            "run_after": run_after,
            "started_at": started_at,
        },
    )
    if inserted.first() is None:
        existing = await session.execute(
            sa.text(
                """
                SELECT id, created_by_user_id, status,
                       total_items, processed_items, created_at,
                       run_after, started_at, completed_at, error, metadata
                FROM batch_jobs
                WHERE id = :job_id
                """
            ),
            {"job_id": job_id},
        )
        row = existing.first()
        return dict(row._mapping) if row else None

    item_insert = sa.text(
        """
        INSERT INTO batch_job_items (
            job_id,
            item_index,
            item_data,
            status
        ) VALUES (
            :job_id,
            :index,
            :data,
            'pending'
        )
        ON CONFLICT (job_id, item_index) DO NOTHING
        """
    )
    for chunk_start, item_chunk in enumerate(_chunked(item_list, JOB_ITEM_WRITE_CHUNK_SIZE)):
        item_params = [
            {
                "job_id": job_id,
                "index": chunk_start * JOB_ITEM_WRITE_CHUNK_SIZE + offset,
                "data": json.dumps(item),
            }
            for offset, item in enumerate(item_chunk)
        ]
        await session.execute(
            item_insert,
            item_params,
        )
    return None


async def reset_failed_job_to_queued_in_session(
    session: Any,
    *,
    job_id: str,
    user_id: str | None,
    items: Iterable[dict[str, Any]],
    metadata: JobMetadata,
) -> bool:
    """Reset a deterministic failed job so replaying the same external event retries it."""
    item_list = list(items)
    metadata_json = json.dumps(json.loads(metadata.to_json()))
    result = await session.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET created_by_user_id = :user_id,
                status = 'queued',
                total_items = :total,
                processed_items = 0,
                metadata = CAST(:metadata AS jsonb),
                started_at = NULL,
                completed_at = NULL,
                error = NULL
            WHERE id = :job_id
              AND status = 'failed'
            RETURNING id
            """
        ),
        {
            "job_id": job_id,
            "user_id": user_id,
            "total": len(item_list),
            "metadata": metadata_json,
        },
    )
    if result.first() is None:
        return False

    await session.execute(sa.text("DELETE FROM batch_job_items WHERE job_id = :job_id"), {"job_id": job_id})
    item_insert = sa.text(
        """
        INSERT INTO batch_job_items (
            job_id,
            item_index,
            item_data,
            status
        ) VALUES (
            :job_id,
            :index,
            :data,
            'pending'
        )
        """
    )
    for chunk_start, item_chunk in enumerate(_chunked(item_list, JOB_ITEM_WRITE_CHUNK_SIZE)):
        item_params = [
            {
                "job_id": job_id,
                "index": chunk_start * JOB_ITEM_WRITE_CHUNK_SIZE + offset,
                "data": json.dumps(item),
            }
            for offset, item in enumerate(item_chunk)
        ]
        await session.execute(item_insert, item_params)
    return True


async def reset_failed_job_to_queued(
    *,
    job_id: str,
    user_id: str | None,
    items: Iterable[dict[str, Any]],
    metadata: JobMetadata,
) -> bool:
    db = await get_database()
    async with db.async_session_factory() as session:
        try:
            reset = await reset_failed_job_to_queued_in_session(
                session,
                job_id=job_id,
                user_id=user_id,
                items=items,
                metadata=metadata,
            )
            await session.commit()
            return reset
        except Exception:
            await session.rollback()
            raise


def parse_metadata_dict(metadata: Any) -> dict[str, Any] | None:
    """Coerce a stored job-metadata column into a dict, or None if absent.

    Accepts either the already-decoded JSONB dict that PostgreSQL returns
    or a JSON string (e.g. from drivers/connectors that hand back raw
    text). Anything that isn't a JSON-encoded dict-shaped value becomes
    `None`. A malformed JSON string raises `json.JSONDecodeError` — that
    indicates corruption in the `batch_jobs.metadata` column and must
    surface loudly rather than be papered over.
    """
    if isinstance(metadata, str):
        if not metadata:
            return None
        metadata = json.loads(metadata)
    return metadata if isinstance(metadata, dict) else None


def _decode_json_column(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


async def _fetch_serialized_items(session, job_id: str) -> list[dict[str, Any]]:
    result = await session.execute(
        sa.text(
            """
            SELECT item_data
            FROM batch_job_items
            WHERE job_id = :job_id
            ORDER BY item_index
            """
        ),
        {"job_id": job_id},
    )
    items: list[dict[str, Any]] = []
    for row in result.fetchall():
        item_data = row.item_data if isinstance(row.item_data, dict) else json.loads(row.item_data)
        items.append(item_data)
    return items


async def _attach_request_payload(session, job: dict[str, Any]) -> dict[str, Any]:
    metadata = parse_metadata_dict(job.get("metadata")) or {}
    config = metadata.get("config") if isinstance(metadata.get("config"), dict) else {}
    request_payload = dict(config)
    if "items" not in request_payload:
        request_payload["items"] = await _fetch_serialized_items(session, str(job["id"]))
    job["metadata"] = metadata
    job["request_payload"] = request_payload
    return job


async def get_pending_items(job_id: str, limit: int | None = None) -> list[PendingJobItem]:
    """Fetch items that still need execution for a resumable batch job."""
    db = await get_database()
    async with db.async_session_factory() as session:
        limit_clause = "LIMIT :limit" if limit is not None else ""
        params: dict[str, Any] = {"job_id": job_id}
        if limit is not None:
            params["limit"] = limit
        result = await session.execute(
            sa.text(
                f"""
                SELECT item_index, item_data
                FROM batch_job_items
                WHERE job_id = :job_id
                  AND status IN ('pending', 'processing')
                ORDER BY item_index
                {limit_clause}
                """
            ),
            params,
        )
        items: list[PendingJobItem] = []
        for row in result.fetchall():
            item_data = row.item_data if isinstance(row.item_data, dict) else json.loads(row.item_data)
            items.append(PendingJobItem(index=int(row.item_index), data=item_data))
        return items


async def get_failed_items(job_id: str, limit: int | None = None) -> list[PendingJobItem]:
    """Fetch failed items from a completed or partially completed batch for retry."""
    db = await get_database()
    async with db.async_session_factory() as session:
        limit_clause = "LIMIT :limit" if limit is not None else ""
        params: dict[str, Any] = {"job_id": job_id}
        if limit is not None:
            params["limit"] = limit
        result = await session.execute(
            sa.text(
                f"""
                SELECT item_index, item_data
                FROM batch_job_items
                WHERE job_id = :job_id
                  AND status = 'failed'
                ORDER BY item_index
                {limit_clause}
                """
            ),
            params,
        )
        items: list[PendingJobItem] = []
        for row in result.fetchall():
            item_data = row.item_data if isinstance(row.item_data, dict) else json.loads(row.item_data)
            items.append(PendingJobItem(index=int(row.item_index), data=item_data))
        return items


async def find_job_by_idempotency_key(
    *,
    user_id: str | None,
    tenant_id: str | None,
    idempotency_key: str,
) -> dict[str, Any] | None:
    """Find an existing job for a submitter/idempotency key."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT id, created_by_user_id, status,
                       total_items, processed_items, created_at,
                       started_at, completed_at, error, metadata
                FROM batch_jobs
                WHERE COALESCE(created_by_user_id, '') = COALESCE(:user_id, '')
                  AND COALESCE(metadata->>'tenant_id', '') = COALESCE(:tenant_id, '')
                  AND metadata->>'idempotency_key' = :idempotency_key
                ORDER BY created_at ASC
                LIMIT 1
                """
            ),
            {"user_id": user_id, "tenant_id": tenant_id, "idempotency_key": idempotency_key},
        )
        row = result.first()
        return dict(row._mapping) if row else None


async def mark_processing(job_id: str) -> bool:
    """Set job status to processing when still queued."""
    db = await get_database()
    now = datetime.now(timezone.utc)
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET status = 'processing',
                    started_at = :now,
                    metadata = jsonb_set(
                        COALESCE(metadata, '{}'::jsonb),
                        '{processing_lease_at}',
                        to_jsonb(CAST(:lease_at AS text)),
                        true
                    )
                WHERE id = :job_id
                  AND status = 'queued'
                  AND (run_after IS NULL OR run_after <= :now)
                """
            ),
            {"job_id": job_id, "now": now, "lease_at": now.isoformat()},
        )
        await session.commit()
        return (result.rowcount or 0) > 0


async def refresh_processing_lease(job_id: str) -> bool:
    """Refresh the heartbeat used by stale-job recovery while a batch is actively processing."""
    db = await get_database()
    lease_at = datetime.now(timezone.utc).isoformat()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET metadata = jsonb_set(
                    COALESCE(metadata, '{}'::jsonb),
                    '{processing_lease_at}',
                    to_jsonb(CAST(:lease_at AS text)),
                    true
                )
                WHERE id = :job_id
                  AND status = 'processing'
                """
            ),
            {"job_id": job_id, "lease_at": lease_at},
        )
        await session.commit()
        return (result.rowcount or 0) > 0


async def increment_child_message_wake_count(job_id: str) -> int:
    """Atomically bump the child→parent wake counter and return the new total.

    Used as the per-delegation loop budget so a child cannot wake its parent an
    unbounded number of times (free-form child↔parent exchange can otherwise
    ping-pong forever). Returns ``0`` when the job row is missing so a vanished
    job reads as "no budget consumed" rather than crashing the child.
    """
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET metadata = jsonb_set(
                    COALESCE(metadata, '{}'::jsonb),
                    '{child_message_wakes}',
                    to_jsonb(COALESCE((metadata->>'child_message_wakes')::int, 0) + 1),
                    true
                )
                WHERE id = :job_id
                RETURNING (metadata->>'child_message_wakes')::int AS wakes
                """
            ),
            {"job_id": job_id},
        )
        row = result.first()
        await session.commit()
        if row is None:
            return 0
        return int(row._mapping["wakes"])


async def mark_completed(job_id: str) -> bool:
    """Mark job as completed when still processing."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET status = 'completed',
                    completed_at = :now,
                    metadata = COALESCE(metadata, '{}'::jsonb) - 'processing_lease_at'
                WHERE id = :job_id
                  AND status = 'processing'
                """
            ),
            {"job_id": job_id, "now": datetime.now(timezone.utc)},
        )
        await session.commit()
        return (result.rowcount or 0) > 0


async def mark_async_job_terminal_in_session(
    session: Any,
    *,
    job_id: str,
    status: str,
    error: str | None,
    completed_at: datetime | None = None,
) -> bool:
    """Mark an async job terminal inside the caller's transaction."""
    if status not in ASYNC_JOB_TERMINAL_STATUSES:
        raise ValueError(f"Unsupported async job terminal status: {status!r}")
    now = completed_at or datetime.now(timezone.utc)
    result = await session.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET status = :status,
                completed_at = :completed_at,
                error = :error,
                metadata = COALESCE(metadata, '{}'::jsonb) - 'processing_lease_at'
            WHERE id = :job_id
              AND status = 'processing'
            """
        ),
        {
            "job_id": job_id,
            "status": status,
            "completed_at": now,
            "error": error,
        },
    )
    return (result.rowcount or 0) > 0


async def mark_failed(job_id: str, error: str) -> bool:
    """Mark job as failed when still processing."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET status = 'failed',
                    error = :error,
                    completed_at = :now,
                    metadata = COALESCE(metadata, '{}'::jsonb) - 'processing_lease_at'
                WHERE id = :job_id
                  AND status = 'processing'
                """
            ),
            {"job_id": job_id, "error": error, "now": datetime.now(timezone.utc)},
        )
        await session.commit()
        return (result.rowcount or 0) > 0


async def retry_processing_job(
    job_id: str,
    error: str,
    *,
    max_attempts: int,
    retry_backoff_seconds: int | None = None,
) -> bool:
    """Move a processing job back to queued when it still has retry budget."""
    if max_attempts <= 1:
        return False
    if retry_backoff_seconds is not None and retry_backoff_seconds <= 0:
        raise ValueError("retry_backoff_seconds must be positive")
    db = await get_database()
    now = datetime.now(timezone.utc)
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET status = 'queued',
                    started_at = NULL,
                    completed_at = NULL,
                    error = :error,
                    run_after = CASE
                        WHEN :retry_backoff_seconds IS NULL THEN run_after
                        ELSE :retry_at
                            + (
                                :retry_backoff_seconds
                                * (COALESCE((metadata->>'failed_attempts')::int, 0) + 1)
                            ) * INTERVAL '1 second'
                    END,
                    metadata = jsonb_set(
                        COALESCE(metadata, '{}'::jsonb) - 'processing_lease_at',
                        '{failed_attempts}',
                        to_jsonb(COALESCE((metadata->>'failed_attempts')::int, 0) + 1),
                        true
                    ) || jsonb_build_object('last_retry_at', CAST(:retry_at AS text))
                WHERE id = :job_id
                  AND status = 'processing'
                  AND COALESCE((metadata->>'failed_attempts')::int, 0) + 1 < :max_attempts
                """
            ),
            {
                "job_id": job_id,
                "error": error,
                "max_attempts": max_attempts,
                "retry_at": now,
                "retry_backoff_seconds": retry_backoff_seconds,
            },
        )
        await session.commit()
        return (result.rowcount or 0) > 0


async def defer_processing_job(job_id: str, error: str, *, delay_seconds: float) -> bool:
    """Return a processing job to the queue after a delay without consuming retry budget."""
    db = await get_database()
    run_after = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET status = 'queued',
                    started_at = NULL,
                    completed_at = NULL,
                    error = :error,
                    run_after = :run_after,
                    metadata = COALESCE(metadata, '{}'::jsonb) - 'processing_lease_at'
                WHERE id = :job_id
                  AND status = 'processing'
                """
            ),
            {"job_id": job_id, "error": error, "run_after": run_after},
        )
        await session.commit()
        return (result.rowcount or 0) > 0


async def mark_provider_batch_submitted(job_id: str, provider_metadata: dict[str, Any]) -> bool:
    """Move a locally claimed job into external provider ownership."""
    db = await get_database()
    provider_payload = dict(provider_metadata)
    provider_payload.setdefault("submitted_at", datetime.now(timezone.utc).isoformat())
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET status = 'submitted',
                    metadata = jsonb_set(
                        COALESCE(metadata, '{}'::jsonb) - 'processing_lease_at',
                        '{provider_batch}',
                        CAST(:provider_metadata AS jsonb),
                        true
                    )
                WHERE id = :job_id
                  AND status = 'processing'
                """
            ),
            {"job_id": job_id, "provider_metadata": json.dumps(provider_payload)},
        )
        await session.commit()
        return (result.rowcount or 0) > 0


async def update_provider_batch_metadata(job_id: str, provider_metadata: dict[str, Any]) -> bool:
    """Merge fresh provider-batch metadata while the job is submitted."""
    db = await get_database()
    payload = dict(provider_metadata)
    payload["last_polled_at"] = datetime.now(timezone.utc).isoformat()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET metadata = jsonb_set(
                    COALESCE(metadata, '{}'::jsonb),
                    '{provider_batch}',
                    COALESCE(metadata->'provider_batch', '{}'::jsonb) || CAST(:provider_metadata AS jsonb),
                    true
                )
                WHERE id = :job_id
                  AND status = 'submitted'
                """
            ),
            {"job_id": job_id, "provider_metadata": json.dumps(payload)},
        )
        await session.commit()
        return (result.rowcount or 0) > 0


async def mark_provider_batch_completed(job_id: str) -> bool:
    """Mark an externally submitted provider batch as completed."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET status = 'completed',
                    completed_at = :now,
                    metadata = COALESCE(metadata, '{}'::jsonb) - 'processing_lease_at'
                WHERE id = :job_id
                  AND status = 'submitted'
                """
            ),
            {"job_id": job_id, "now": datetime.now(timezone.utc)},
        )
        await session.commit()
        return (result.rowcount or 0) > 0


async def mark_provider_batch_failed(job_id: str, error: str) -> bool:
    """Mark an externally submitted provider batch as failed."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET status = 'failed',
                    error = :error,
                    completed_at = :now,
                    metadata = COALESCE(metadata, '{}'::jsonb) - 'processing_lease_at'
                WHERE id = :job_id
                  AND status = 'submitted'
                """
            ),
            {"job_id": job_id, "error": error, "now": datetime.now(timezone.utc)},
        )
        await session.commit()
        return (result.rowcount or 0) > 0


async def mark_cancelled(job_id: str, reason: str | None = None) -> bool:
    """Mark job cancelled and cancel any pending items."""
    db = await get_database()
    now = datetime.now(timezone.utc)
    cancel_reason = reason or "Operation cancelled by user request"
    async with db.async_session_factory() as session:
        try:
            status_result = await session.execute(
                sa.text(
                    """
                    UPDATE batch_jobs
                    SET status = 'cancelled',
                        error = :error,
                        completed_at = :now,
                        metadata = COALESCE(metadata, '{}'::jsonb) - 'processing_lease_at'
                    WHERE id = :job_id
                      AND status IN ('queued', 'processing', 'submitted')
                    """
                ),
                {"job_id": job_id, "error": cancel_reason, "now": now},
            )

            if (status_result.rowcount or 0) == 0:
                await session.commit()
                return False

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

            await session.commit()
            return True
        except Exception:
            await session.rollback()
            raise


async def save_results(
    job_id: str,
    results: list[dict[str, Any]],
) -> None:
    """
    Persist per-item results and update processed count.

    Each result dict should include keys:
        - index: int
        - success: bool
        - result: Any
        - error: str | None
    """

    db = await get_database()
    async with db.async_session_factory() as session:
        try:
            now = datetime.now(timezone.utc)
            completed_params: list[dict[str, Any]] = []
            cancelled_params: list[dict[str, Any]] = []
            failed_params: list[dict[str, Any]] = []
            for record in results:
                record_status = record.get("status")
                if record_status is not None and record_status != "cancelled":
                    raise ValueError(
                        f"Unsupported batch result status override: {record_status!r}; "
                        "only 'cancelled' may override the success-derived status"
                    )
                if record_status == "cancelled":
                    result_value = record.get("result")
                    cancelled_params.append(
                        {
                            "job_id": job_id,
                            "index": record["index"],
                            "result": json.dumps(result_value) if result_value is not None else None,
                            "error": record.get("error"),
                            "now": now,
                        }
                    )
                elif record["success"]:
                    result_value = record.get("result")
                    completed_params.append(
                        {
                            "job_id": job_id,
                            "index": record["index"],
                            "result": json.dumps(result_value) if result_value is not None else None,
                            "now": now,
                        }
                    )
                else:
                    failed_params.append(
                        {
                            "job_id": job_id,
                            "index": record["index"],
                            "error": record.get("error"),
                            "now": now,
                        }
                    )

            if completed_params:
                completed_update = sa.text(
                    """
                    UPDATE batch_job_items
                    SET status = 'completed',
                        result = CAST(:result AS jsonb),
                        processed_at = :now
                    WHERE job_id = :job_id
                      AND item_index = :index
                      AND status IN ('pending', 'processing')
                    """
                )
                for param_chunk in _chunked(completed_params, JOB_ITEM_WRITE_CHUNK_SIZE):
                    await session.execute(completed_update, param_chunk)
            if cancelled_params:
                cancelled_update = sa.text(
                    """
                    UPDATE batch_job_items
                    SET status = 'cancelled',
                        result = CAST(:result AS jsonb),
                        error = :error,
                        processed_at = :now
                    WHERE job_id = :job_id
                      AND item_index = :index
                      AND status IN ('pending', 'processing')
                    """
                )
                for param_chunk in _chunked(cancelled_params, JOB_ITEM_WRITE_CHUNK_SIZE):
                    await session.execute(cancelled_update, param_chunk)
            if failed_params:
                failed_update = sa.text(
                    """
                    UPDATE batch_job_items
                    SET status = 'failed',
                        error = :error,
                        processed_at = :now
                    WHERE job_id = :job_id
                      AND item_index = :index
                      AND status IN ('pending', 'processing')
                    """
                )
                for param_chunk in _chunked(failed_params, JOB_ITEM_WRITE_CHUNK_SIZE):
                    await session.execute(failed_update, param_chunk)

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
            processed = int(processed_result.scalar() or 0)

            await session.execute(
                sa.text(
                    """
                    UPDATE batch_jobs
                    SET processed_items = :processed
                    WHERE id = :job_id
                    """
                ),
                {"job_id": job_id, "processed": processed},
            )

            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def get_status(job_id: str) -> dict[str, Any] | None:
    """Fetch job status row."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT id, created_by_user_id, status,
                       total_items, processed_items, created_at,
                       started_at, completed_at, error, metadata
                FROM batch_jobs
                WHERE id = :job_id
                """
            ),
            {"job_id": job_id},
        )
        row = result.first()
        return dict(row._mapping) if row else None


async def get_results(
    job_id: str,
    offset: int,
    limit: int,
) -> list[dict[str, Any]]:
    """Fetch paginated job item results."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT item_index, item_data, status, result, error, processed_at
                FROM batch_job_items
                WHERE job_id = :job_id
                ORDER BY item_index
                LIMIT :limit OFFSET :offset
                """
            ),
            {"job_id": job_id, "limit": limit, "offset": offset},
        )
        rows = result.fetchall()

    records: list[dict[str, Any]] = []
    for row in rows:
        item_data = _decode_json_column(row.item_data)
        result_data = _decode_json_column(row.result) if row.result is not None else None
        records.append(
            {
                "index": row.item_index,
                "input": item_data,
                "status": row.status,
                "result": result_data,
                "error": row.error,
                "processed_at": row.processed_at.isoformat() if row.processed_at else None,
            }
        )

    return records


async def count_results(job_id: str) -> int:
    """Count all item result rows for a job."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT COUNT(*) AS total_count
                FROM batch_job_items
                WHERE job_id = :job_id
                """
            ),
            {"job_id": job_id},
        )
        return int(result.scalar() or 0)


async def count_item_statuses(job_id: str) -> dict[str, int]:
    """Count job items by status for checkpoint-aware finalization."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT status, COUNT(*) AS status_count
                FROM batch_job_items
                WHERE job_id = :job_id
                GROUP BY status
                """
            ),
            {"job_id": job_id},
        )
        return {str(row.status): int(row.status_count or 0) for row in result.fetchall()}


async def get_job(job_id: str) -> dict[str, Any] | None:
    """
    Get a job by ID with its request payload.

    Args:
        job_id: The job ID to fetch

    Returns:
        Job dict with request_payload, or None if not found
    """
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT id, created_by_user_id, status,
                       total_items, processed_items, created_at,
                       started_at, completed_at, error, metadata
                FROM batch_jobs
                WHERE id = :job_id
                """
            ),
            {"job_id": job_id},
        )
        row = result.first()
        if not row:
            return None

        job = dict(row._mapping)

        return await _attach_request_payload(session, job)


async def get_pending_jobs(
    tenant_id: str | None = None,
    limit: int = 10,
    include_request_payload: bool = True,
) -> list[dict[str, Any]]:
    """
    Get pending (queued) jobs, optionally filtered by tenant.

    Args:
        tenant_id: Optional tenant scope for queued jobs
        limit: Maximum number of jobs to return
        include_request_payload: Include the serialized item payloads with
            each job. Workers set this false so polling stays cheap for very
            large queued jobs; processors fetch only pending rows after they
            claim a job.

    Returns:
        List of pending job dicts
    """
    clauses = ["status = 'queued'", "(run_after IS NULL OR run_after <= :now)"]
    params: dict[str, Any] = {"limit": limit, "now": datetime.now(timezone.utc)}
    if tenant_id is not None:
        clauses.append("metadata->>'tenant_id' = CAST(:tenant_id AS text)")
        params["tenant_id"] = tenant_id
    where_clause = " AND ".join(clauses)

    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                f"""
                SELECT id, created_by_user_id, status,
                       total_items, processed_items, created_at,
                       run_after, started_at, completed_at, error, metadata
                FROM batch_jobs
                WHERE {where_clause}
                ORDER BY created_at ASC
                LIMIT :limit
                """
            ),
            params,
        )

        rows = result.fetchall()
        jobs = []
        for row in rows:
            job = dict(row._mapping)
            if include_request_payload:
                job = await _attach_request_payload(session, job)
            else:
                job["metadata"] = parse_metadata_dict(job.get("metadata")) or {}
            jobs.append(job)

        return jobs


async def get_batch_queue_depth(tenant_id: str | None = None) -> dict[str, Any]:
    """Return queued batch-job depth for one tenant or the current tenant database."""
    clauses = ["status = 'queued'"]
    params: dict[str, Any] = {}
    if tenant_id is not None:
        clauses.append("metadata->>'tenant_id' = CAST(:tenant_id AS text)")
        params["tenant_id"] = tenant_id
    where_clause = " AND ".join(clauses)

    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                f"""
                SELECT COUNT(*) AS pending,
                       MIN(created_at) AS oldest_pending_at
                FROM batch_jobs
                WHERE {where_clause}
                """
            ),
            params,
        )
        row = result.mappings().one()
        return {
            "pending": int(row["pending"] or 0),
            "oldest_pending_at": row["oldest_pending_at"],
        }


async def get_submitted_provider_jobs(
    tenant_id: str | None = None,
    limit: int = 10,
    include_request_payload: bool = True,
) -> list[dict[str, Any]]:
    """Fetch provider-batch jobs accepted by an external provider and awaiting polling."""
    clauses = ["status = 'submitted'", "metadata ? 'provider_batch'"]
    params: dict[str, Any] = {"limit": limit}
    if tenant_id is not None:
        clauses.append("metadata->>'tenant_id' = CAST(:tenant_id AS text)")
        params["tenant_id"] = tenant_id
    where_clause = " AND ".join(clauses)

    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                f"""
                SELECT id, created_by_user_id, status,
                       total_items, processed_items, created_at,
                       started_at, completed_at, error, metadata
                FROM batch_jobs
                WHERE {where_clause}
                ORDER BY COALESCE((metadata->'provider_batch'->>'last_polled_at')::timestamptz, started_at, created_at)
                LIMIT :limit
                """
            ),
            params,
        )

        jobs: list[dict[str, Any]] = []
        for row in result.fetchall():
            job = dict(row._mapping)
            if include_request_payload:
                job = await _attach_request_payload(session, job)
            else:
                job["metadata"] = parse_metadata_dict(job.get("metadata")) or {}
            jobs.append(job)
        return jobs


async def list_jobs(
    *,
    user_id: str | None,
    tenant_id: str | None,
    status: str | None = None,
    operation: str | None = None,
    conversation_id: str | None = None,
    offset: int = 0,
    limit: int = 100,
) -> tuple[list[dict[str, Any]], int]:
    """List jobs owned by a user with optional filters."""
    clauses = ["created_by_user_id IS NOT DISTINCT FROM :user_id"]
    params: dict[str, Any] = {"user_id": user_id, "offset": offset, "limit": limit}
    if tenant_id is not None:
        clauses.append("metadata->>'tenant_id' = :tenant_id")
        params["tenant_id"] = tenant_id
    if status:
        clauses.append("status = :status")
        params["status"] = status
    if operation:
        clauses.append("metadata->>'operation' = :operation")
        params["operation"] = operation
    if conversation_id is not None:
        clauses.append("metadata->'config'->>'conversation_id' = :conversation_id")
        params["conversation_id"] = conversation_id
    where_clause = " AND ".join(clauses)

    db = await get_database()
    async with db.async_session_factory() as session:
        total_result = await session.execute(
            sa.text(f"SELECT COUNT(*) FROM batch_jobs WHERE {where_clause}"),
            params,
        )
        total = int(total_result.scalar() or 0)
        result = await session.execute(
            sa.text(
                f"""
                SELECT id, created_by_user_id, status,
                       total_items, processed_items, created_at,
                       started_at, completed_at, error, metadata
                FROM batch_jobs
                WHERE {where_clause}
                ORDER BY created_at DESC
                LIMIT :limit OFFSET :offset
                """
            ),
            params,
        )
        return [dict(row._mapping) for row in result.fetchall()], total


async def delete_job(job_id: str) -> bool:
    """Delete a batch job and its items."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text("DELETE FROM batch_jobs WHERE id = :job_id"),
            {"job_id": job_id},
        )
        await session.commit()
        return (result.rowcount or 0) > 0


async def recover_stale_batch_jobs(
    tenant_id: str | None = None,
    stale_after_seconds: int = 1800,
) -> int:
    """Recover non-async batch jobs stuck in 'processing' beyond the threshold.

    Covers the case where a worker crashes after mark_processing but before
    completing the job. Self-managed request-task jobs are terminally failed
    because the batch worker cannot safely replay them; worker-owned jobs are
    reset to 'queued'. Async jobs (tool_async/sub_agent_async) have their own
    recovery path in recover_stale_async_jobs.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=stale_after_seconds)
    now = datetime.now(timezone.utc)
    managed_error = "Background job did not report completion before the stale timeout"
    db = await get_database()
    async with db.async_session_factory() as session:
        tenant_clause = "AND metadata->>'tenant_id' = :tenant_id" if tenant_id else ""
        managed_result = await session.execute(
            sa.text(
                f"""
                WITH stale_jobs AS (
                    UPDATE batch_jobs
                    SET status = 'failed',
                        error = :managed_error,
                        processed_items = total_items,
                        completed_at = :now,
                        metadata = COALESCE(metadata, '{{}}'::jsonb) - 'processing_lease_at'
                    WHERE status = 'processing'
                      AND started_at IS NOT NULL
                      AND COALESCE((metadata->>'processing_lease_at')::timestamptz, started_at) < :cutoff
                      AND metadata->'config'->>'managed_by' = :managed_by
                      {tenant_clause}
                    RETURNING id
                ), failed_items AS (
                    UPDATE batch_job_items
                    SET status = 'failed',
                        error = :managed_error,
                        processed_at = :now
                    WHERE job_id IN (SELECT id FROM stale_jobs)
                      AND status IN ('pending', 'processing')
                    RETURNING job_id
                )
                SELECT
                    (SELECT COUNT(*) FROM stale_jobs) AS failed_count,
                    (SELECT COUNT(*) FROM failed_items) AS failed_item_count
                """
            ),
            {
                "cutoff": cutoff,
                "now": now,
                "managed_error": managed_error,
                "managed_by": SELF_MANAGED_JOB_MARKER,
                **({"tenant_id": tenant_id} if tenant_id else {}),
            },
        )
        managed_counts = managed_result.mappings().one()
        failed_managed = int(managed_counts["failed_count"] or 0)
        failed_managed_items = int(managed_counts["failed_item_count"] or 0)
        result = await session.execute(
            sa.text(
                f"""
                UPDATE batch_jobs
                SET status = 'queued',
                    started_at = NULL,
                    metadata = COALESCE(metadata, '{{}}'::jsonb) - 'processing_lease_at'
                WHERE status = 'processing'
                  AND started_at IS NOT NULL
                  AND COALESCE((metadata->>'processing_lease_at')::timestamptz, started_at) < :cutoff
                  AND (
                      metadata->>'operation' IS NULL
                      OR metadata->>'operation' NOT IN {_ASYNC_JOB_OPERATIONS_SQL}
                  )
                  AND COALESCE(metadata->'config'->>'managed_by', '') <> :managed_by
                  {tenant_clause}
                """
            ),
            {
                "cutoff": cutoff,
                "managed_by": SELF_MANAGED_JOB_MARKER,
                **({"tenant_id": tenant_id} if tenant_id else {}),
            },
        )
        recovered = int(result.rowcount or 0)
        await session.commit()
    if recovered or failed_managed:
        logger.info(
            f"Recovered {recovered} stale batch job(s) and failed {failed_managed} self-managed "
            f"background job(s) with {failed_managed_items} item(s) for tenant {tenant_id or 'all'}"
        )
    return recovered + failed_managed


def _recovered_background_result(status: str, item_rows: list[Any], error: str | None) -> Any:
    if status == "completed":
        results = [_decode_json_column(getattr(item_row, "result", None)) for item_row in item_rows]
        if len(results) == 1:
            return results[0]
        return {"results": results}
    if status == "cancelled":
        result = next(
            (
                _decode_json_column(getattr(item_row, "result", None))
                for item_row in item_rows
                if getattr(item_row, "result", None) is not None
            ),
            None,
        )
        if isinstance(result, dict):
            return result
        return {"cancelled": True, "status": "cancelled", "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED}

    item_error = next(
        (
            str(item_row.error)
            for item_row in item_rows
            if getattr(item_row, "error", None) is not None and str(item_row.error)
        ),
        None,
    )
    message = item_error or error or "Recovered stale async job with terminal item state"
    return {"error_message": message, "error_type": "RecoveredStaleAsyncJob"}


def _classify_stale_async_items(item_rows: list[Any]) -> tuple[str | None, str | None]:
    """Return the terminal job state implied by persisted items, or requeue."""
    item_statuses = [str(item_row.status) for item_row in item_rows]
    if item_statuses and all(status == "completed" for status in item_statuses):
        return "completed", None
    if any(status == "failed" for status in item_statuses):
        return "failed", "Recovered stale async job with failed item state"
    if any(status == "cancelled" for status in item_statuses):
        return "cancelled", "Recovered stale async job with cancelled item state"
    return None, None


async def recover_stale_async_jobs(
    tenant_id: str | None = None,
    stale_after_seconds: int = 900,
    limit: int = STALE_ASYNC_RECOVERY_BATCH_SIZE,
) -> int:
    """Recover one bounded batch of stale async jobs left processing across restarts."""
    if limit <= 0:
        raise ValueError("Stale async recovery limit must be positive")

    cutoff = datetime.now(timezone.utc) - timedelta(seconds=stale_after_seconds)
    db = await get_database()
    recovered = 0
    changed_conversations: set[tuple[str | None, str]] = set()
    follow_up_outbox_rows: list[tuple[str, dict[str, Any]]] = []
    async with db.async_session_factory() as session:
        try:
            tenant_clause = "AND metadata->>'tenant_id' = :tenant_id" if tenant_id is not None else ""
            result = await session.execute(
                sa.text(
                    f"""
                    SELECT id, total_items, metadata, started_at
                    FROM batch_jobs
                    WHERE status = 'processing'
                      AND started_at IS NOT NULL
                      AND COALESCE((metadata->>'processing_lease_at')::timestamptz, started_at) < :cutoff
                      AND metadata->>'operation' IN {_ASYNC_JOB_OPERATIONS_SQL}
                      {tenant_clause}
                    ORDER BY started_at ASC, id ASC
                    LIMIT :limit
                    """
                ),
                {
                    "cutoff": cutoff,
                    "limit": limit,
                    **({"tenant_id": tenant_id} if tenant_id is not None else {}),
                },
            )
            stale_jobs = result.fetchall()
            now = datetime.now(timezone.utc)

            if not stale_jobs:
                await session.commit()
                return 0

            stale_job_ids = [str(row.id) for row in stale_jobs]
            item_result = await session.execute(
                sa.text(
                    """
                    SELECT job_id, status, result, error
                    FROM batch_job_items
                    WHERE job_id = ANY(CAST(:job_ids AS VARCHAR(255)[]))
                    ORDER BY job_id, item_index
                    """
                ),
                {"job_ids": stale_job_ids},
            )
            item_rows_by_job_id: dict[str, list[Any]] = {job_id: [] for job_id in stale_job_ids}
            for item_row in item_result.fetchall():
                item_rows_by_job_id.setdefault(str(item_row.job_id), []).append(item_row)

            candidates: list[_StaleAsyncRecoveryCandidate] = []
            for row in stale_jobs:
                metadata = row.metadata
                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except json.JSONDecodeError as e:
                        logger.warning(
                            f"Skipping stale job with invalid metadata JSON (job_id={row.id}): {e}",
                        )
                        continue
                if not isinstance(metadata, dict):
                    continue

                operation = metadata.get("operation")
                metadata_tenant_id = metadata.get("tenant_id")
                config = metadata.get("config") if isinstance(metadata.get("config"), dict) else {}
                if operation not in ASYNC_JOB_OPERATIONS:
                    continue
                if tenant_id is not None and metadata_tenant_id != tenant_id:
                    continue

                job_id = str(row.id)
                item_records = item_rows_by_job_id[job_id]
                status, error = _classify_stale_async_items(item_records)
                candidates.append(
                    _StaleAsyncRecoveryCandidate(
                        job_id=job_id,
                        total_items=int(row.total_items or 0),
                        started_at=row.started_at,
                        metadata=metadata,
                        config=config,
                        item_rows=item_records,
                        status=status,
                        error=error,
                    )
                )

            requeue_candidates = [candidate for candidate in candidates if candidate.status is None]
            terminal_candidates = [candidate for candidate in candidates if candidate.status is not None]

            if requeue_candidates:
                requeue_result = await session.execute(
                    sa.text(
                        """
                        UPDATE batch_jobs AS jobs
                        SET status = 'queued',
                            processed_items = 0,
                            started_at = NULL,
                            completed_at = NULL,
                            error = NULL,
                            metadata = COALESCE(jobs.metadata, '{}'::jsonb) - 'processing_lease_at'
                        FROM unnest(
                            CAST(:job_ids AS VARCHAR(255)[]),
                            CAST(:started_ats AS TIMESTAMPTZ[])
                        ) AS candidates(id, started_at)
                        WHERE jobs.id = candidates.id
                          AND jobs.status = 'processing'
                          AND jobs.started_at = candidates.started_at
                          AND COALESCE(
                              (jobs.metadata->>'processing_lease_at')::timestamptz,
                              jobs.started_at
                          ) < :cutoff
                        RETURNING jobs.id
                        """
                    ),
                    {
                        "job_ids": [candidate.job_id for candidate in requeue_candidates],
                        "started_ats": [candidate.started_at for candidate in requeue_candidates],
                        "cutoff": cutoff,
                    },
                )
                requeued_job_ids = {str(requeued_row.id) for requeued_row in requeue_result.fetchall()}
                skipped_requeue_ids = {candidate.job_id for candidate in requeue_candidates} - requeued_job_ids
                for skipped_job_id in sorted(skipped_requeue_ids):
                    logger.info(f"Skipping stale job {skipped_job_id} — started_at changed (worker still alive?)")

                if requeued_job_ids:
                    await session.execute(
                        sa.text(
                            """
                            UPDATE batch_job_items
                            SET status = 'pending',
                                result = NULL,
                                error = NULL,
                                processed_at = NULL
                            WHERE job_id = ANY(CAST(:job_ids AS VARCHAR(255)[]))
                            """
                        ),
                        {"job_ids": sorted(requeued_job_ids)},
                    )
                    requeued_part_ids = sorted(
                        {
                            tool_call_id.strip()
                            for candidate in requeue_candidates
                            if candidate.job_id in requeued_job_ids
                            and isinstance((tool_call_id := candidate.config.get("tool_call_id")), str)
                            and tool_call_id.strip()
                        }
                    )
                    if requeued_part_ids:
                        await session.execute(
                            sa.text(
                                """
                                UPDATE conversation_parts
                                SET status = 'queued'
                                WHERE id = ANY(CAST(:part_ids AS VARCHAR(255)[]))
                                """
                            ),
                            {"part_ids": requeued_part_ids},
                        )
                    recovered += len(requeued_job_ids)

            terminal_job_ids: set[str] = set()
            if terminal_candidates:
                terminal_result = await session.execute(
                    sa.text(
                        """
                        UPDATE batch_jobs AS jobs
                        SET status = recovered.status,
                            processed_items = recovered.processed_items,
                            completed_at = :completed_at,
                            error = recovered.error,
                            metadata = COALESCE(jobs.metadata, '{}'::jsonb) - 'processing_lease_at'
                        FROM unnest(
                            CAST(:job_ids AS VARCHAR(255)[]),
                            CAST(:statuses AS VARCHAR(50)[]),
                            CAST(:processed_items AS INTEGER[]),
                            CAST(:errors AS TEXT[])
                        ) AS recovered(id, status, processed_items, error)
                        WHERE jobs.id = recovered.id
                          AND jobs.status = 'processing'
                          AND COALESCE(
                              (jobs.metadata->>'processing_lease_at')::timestamptz,
                              jobs.started_at
                          ) < :cutoff
                        RETURNING jobs.id
                        """
                    ),
                    {
                        "job_ids": [candidate.job_id for candidate in terminal_candidates],
                        "statuses": [candidate.status for candidate in terminal_candidates],
                        "processed_items": [
                            candidate.total_items or len(candidate.item_rows) for candidate in terminal_candidates
                        ],
                        "errors": [candidate.error for candidate in terminal_candidates],
                        "completed_at": now,
                        "cutoff": cutoff,
                    },
                )
                terminal_job_ids = {str(terminal_row.id) for terminal_row in terminal_result.fetchall()}
                skipped_terminal_ids = {candidate.job_id for candidate in terminal_candidates} - terminal_job_ids
                for skipped_job_id in sorted(skipped_terminal_ids):
                    logger.info(f"Skipping stale job {skipped_job_id} — processing lease changed (worker still alive?)")

            terminal_part_ids = sorted(
                {
                    tool_call_id.strip()
                    for candidate in terminal_candidates
                    if candidate.job_id in terminal_job_ids
                    and isinstance((tool_call_id := candidate.config.get("tool_call_id")), str)
                    and tool_call_id.strip()
                }
            )
            request_rows_by_id: dict[str, Any] = {}
            if terminal_part_ids:
                request_result = await session.execute(
                    sa.text(
                        """
                        SELECT id, conversation_id, part_type, call_id, parent_call_id, root_call_id,
                               tool_name, started_at
                        FROM conversation_parts
                        WHERE id = ANY(CAST(:part_ids AS VARCHAR(255)[]))
                        """
                    ),
                    {"part_ids": terminal_part_ids},
                )
                request_rows_by_id = {str(request_row.id): request_row for request_row in request_result.fetchall()}

            non_request_part_ids_by_status: dict[str, list[str]] = {}
            for candidate in terminal_candidates:
                if candidate.job_id not in terminal_job_ids:
                    continue
                recovered += 1
                tool_call_id = candidate.config.get("tool_call_id")
                if not isinstance(tool_call_id, str) or not tool_call_id.strip():
                    continue
                part_id = tool_call_id.strip()
                request_row = request_rows_by_id.get(part_id)
                if request_row and is_execution_request_part_type(request_row.part_type):
                    request_conversation_id = request_row.conversation_id
                    if (
                        not isinstance(request_conversation_id, str)
                        or not request_conversation_id
                        or request_conversation_id != request_conversation_id.strip()
                    ):
                        raise ValueError("Recovered async job request row is missing a valid conversation_id")
                    status = candidate.status
                    if status is None:
                        raise AssertionError("Terminal recovery candidate is missing a terminal status")
                    background_result = _recovered_background_result(status, candidate.item_rows, candidate.error)
                    output_data = background_result_output_data(background_result)
                    error_info = None if status in {"completed", "cancelled"} else output_data
                    completed_part = await ExecutionService.complete_execution_part(
                        part_id=part_id,
                        output_data=output_data,
                        error_info=error_info,
                        status=status,
                        extra_metadata=background_result_extra_metadata(background_result),
                        session=session,
                    )
                    if completed_part is None:
                        raise ValueError(f"Background execution part not found: {part_id}")
                    metadata_tenant_id = candidate.metadata.get("tenant_id")
                    changed_conversations.add(
                        (
                            metadata_tenant_id if isinstance(metadata_tenant_id, str) else tenant_id,
                            str(request_row.conversation_id),
                        )
                    )
                    operation = candidate.metadata.get("operation")
                    role = _BACKGROUND_COMPLETION_ROLES_BY_OPERATION.get(operation)
                    if status in {"completed", "failed"} and role is not None:
                        display_name = candidate.config.get("display_name")
                        trigger_display = (
                            f"{display_name} completed"
                            if isinstance(display_name, str) and display_name
                            else f"Background {role} completed"
                        )
                        follow_up_payload = build_background_completion_follow_up_payload(
                            job_id=candidate.job_id,
                            conversation_id=request_conversation_id,
                            role=role,
                            tool_name=request_row.tool_name,
                            tool_call_id=part_id,
                            success=status == "completed",
                            result=background_result,
                            trigger_display=trigger_display,
                        )
                        outbox_id = await enqueue_outbox_in_session(
                            session,
                            HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP,
                            follow_up_payload,
                        )
                        follow_up_outbox_rows.append((outbox_id, follow_up_payload))
                else:
                    if candidate.status is None:
                        raise AssertionError("Terminal recovery candidate is missing a terminal status")
                    non_request_part_ids_by_status.setdefault(candidate.status, []).append(part_id)

            for status, part_ids in non_request_part_ids_by_status.items():
                await session.execute(
                    sa.text(
                        """
                        UPDATE conversation_parts
                        SET status = :status,
                            completed_at = COALESCE(completed_at, :completed_at)
                        WHERE id = ANY(CAST(:part_ids AS VARCHAR(255)[]))
                        """
                    ),
                    {"part_ids": sorted(set(part_ids)), "status": status, "completed_at": now},
                )

            await session.commit()
            for outbox_id, payload in follow_up_outbox_rows:
                try:
                    schedule_outbox_apply(outbox_id, HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, payload)
                except (ValueError, TypeError, RuntimeError) as exc:
                    logger.warning(
                        "Failed to schedule recovered background follow-up outbox apply",
                        data={"outbox_id": outbox_id, "job_id": payload.get("job_id"), "error": str(exc)},
                    )
            for changed_tenant_id, changed_conversation_id in changed_conversations:
                await notify_conversation_stream_changed(changed_conversation_id, tenant_id=changed_tenant_id)
            return recovered
        except Exception:
            await session.rollback()
            raise


__all__ = [
    "ASYNC_JOB_OPERATIONS",
    "ASYNC_JOB_RUNNING_STATUSES",
    "ASYNC_JOB_TERMINAL_STATUSES",
    "SELF_MANAGED_JOB_MARKER",
    "SUB_AGENT_ASYNC_JOB_ID_PREFIX",
    "TOOL_ASYNC_JOB_ID_PREFIX",
    "JobMetadata",
    "async_job_id",
    "sub_agent_async_job_id",
    "PendingJobItem",
    "is_running_async_job_status",
    "is_terminal_async_job_status",
    "parse_job_metadata",
    "parse_metadata_dict",
    "public_async_job_status",
    "validate_async_job_access",
    "create_job",
    "create_job_in_session",
    "count_item_statuses",
    "count_results",
    "delete_job",
    "find_job_by_idempotency_key",
    "get_batch_queue_depth",
    "get_failed_items",
    "get_pending_items",
    "get_submitted_provider_jobs",
    "increment_child_message_wake_count",
    "mark_async_job_terminal_in_session",
    "mark_processing",
    "mark_completed",
    "mark_failed",
    "mark_provider_batch_completed",
    "mark_provider_batch_failed",
    "mark_provider_batch_submitted",
    "mark_cancelled",
    "save_results",
    "reset_failed_job_to_queued",
    "reset_failed_job_to_queued_in_session",
    "get_status",
    "get_results",
    "get_job",
    "get_pending_jobs",
    "list_jobs",
    "recover_stale_async_jobs",
    "recover_stale_batch_jobs",
    "refresh_processing_lease",
    "defer_processing_job",
    "update_provider_batch_metadata",
]
