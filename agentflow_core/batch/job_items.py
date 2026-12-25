"""Persist batch items, reconstruct requests and read job results and progress."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa

from agentflow_core.database.connection import get_database
from agentflow_core.database.job_control.job_recovery import _decode_json_column
from agentflow_core.database.legacy_offset import legacy_offset_sql
from agentflow_core.job_control.job_metadata import parse_metadata_dict
from agentflow_core.utils.db_session import session_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


JOB_ITEM_WRITE_CHUNK_SIZE = 1000


def _chunked(items: list[Any], size: int) -> Iterable[list[Any]]:
    for index in range(0, len(items), size):
        yield items[index : index + size]


@dataclass(frozen=True)
class PendingJobItem:
    """One resumable batch item row that still needs worker execution."""

    index: int
    data: dict[str, Any]


async def _insert_job_items_in_session(session: Any, *, job_id: str, item_list: list[dict[str, Any]]) -> None:
    """Insert a new job's pending items in bounded chunks."""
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
    config = metadata.get("config")
    request_payload: dict[str, Any] = dict(config) if isinstance(config, dict) else {}
    if "items" not in request_payload:
        request_payload["items"] = await _fetch_serialized_items(session, str(job["id"]))
    job["metadata"] = metadata
    job["request_payload"] = request_payload
    return job


async def get_pending_items(
    job_id: str, limit: int | None = None, *, after_index: int | None = None, session: AsyncSession | None = None
) -> list[PendingJobItem]:
    """Fetch items that still need execution for a resumable batch job.

    ``after_index`` skips items at or below that index, which a worker has already taken in index order.
    """
    db = await get_database()
    async with session_scope(db, session) as session:
        limit_clause = "LIMIT :limit" if limit is not None else ""
        after_clause = "AND item_index > :after_index" if after_index is not None else ""
        params: dict[str, Any] = {"job_id": job_id}
        if limit is not None:
            params["limit"] = limit
        if after_index is not None:
            params["after_index"] = after_index
        result = await session.execute(
            sa.text(
                f"""
                SELECT item_index, item_data
                FROM batch_job_items
                WHERE job_id = :job_id
                  AND status IN ('pending', 'processing')
                  {after_clause}
                ORDER BY item_index
                {limit_clause}
                """  # noqa: S608  # QRY-5[literal-fragment]: `after_clause`/`limit_clause` are literals picked by None checks; values bind as :after_index/:limit
            ),
            params,
        )
        items: list[PendingJobItem] = []
        for row in result.fetchall():
            item_data = row.item_data if isinstance(row.item_data, dict) else json.loads(row.item_data)
            items.append(PendingJobItem(index=int(row.item_index), data=item_data))
        return items


async def get_failed_items(
    job_id: str, limit: int | None = None, *, session: AsyncSession | None = None
) -> list[PendingJobItem]:
    """Fetch failed items from a completed or partially completed batch for retry."""
    db = await get_database()
    async with session_scope(db, session) as session:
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
                """  # noqa: S608  # QRY-5[literal-fragment]: `limit_clause` is a literal picked by a None check; the value binds as :limit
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
    idempotency_key: str,
    session: AsyncSession | None = None,
) -> dict[str, Any] | None:
    """Find an existing job for a submitter/idempotency key."""
    db = await get_database()
    async with session_scope(db, session) as session:
        result = await session.execute(
            sa.text(
                """
                SELECT id, created_by_user_id, status,
                       total_items, processed_items, created_at,
                       started_at, claim_started_at, heartbeat_at,
                       lease_expires_at, completed_at, error, metadata
                FROM batch_jobs
                WHERE COALESCE(created_by_user_id, '') = COALESCE(:user_id, '')
                  AND idempotency_key = :idempotency_key
                ORDER BY created_at ASC
                LIMIT 1
                """
            ),
            {"user_id": user_id, "idempotency_key": idempotency_key},
        )
        row = result.first()
        return dict(row._mapping) if row else None


async def _write_results_in_session(
    session: Any, job_id: str, results: list[dict[str, Any]], *, recount_progress: bool = True
) -> None:
    """
    Persist per-item results and update processed count.

    Each result dict should include keys:
        - index: int
        - success: bool
        - result: Any
        - error: str | None
    """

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

    if recount_progress:
        await _recount_progress_in_session(session, job_id)


async def _recount_progress_in_session(session: Any, job_id: str) -> None:
    await session.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET processed_items = (
                SELECT COUNT(*)
                FROM batch_job_items
                WHERE job_id = :job_id
                  AND status <> 'pending'
            )
            WHERE id = :job_id
            """
        ),
        {"job_id": job_id},
    )


async def get_status(job_id: str, *, session: AsyncSession | None = None) -> dict[str, Any] | None:
    """Fetch job status row."""
    db = await get_database()
    async with session_scope(db, session) as session:
        result = await session.execute(
            sa.text(
                """
                SELECT id, created_by_user_id, status,
                       total_items, processed_items, created_at,
                       started_at, claim_started_at, heartbeat_at,
                       lease_expires_at, completed_at, error, metadata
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
    *,
    limit: int,
    after_index: int | None = None,
    legacy_offset: int = 0,
    session: AsyncSession | None = None,
) -> list[dict[str, Any]]:
    """Job item results in ``item_index`` order, starting after ``after_index`` (keyset on the primary key)."""
    db = await get_database()
    async with session_scope(db, session) as session:
        result = await session.execute(
            sa.text(
                f"""
                SELECT item_index, item_data, status, result, error, processed_at
                FROM batch_job_items
                WHERE job_id = :job_id AND (CAST(:after_index AS integer) IS NULL OR item_index > :after_index)
                ORDER BY item_index
                LIMIT :limit{legacy_offset_sql(legacy_offset)}
                """  # noqa: S608  # QRY-5[literal-fragment]: the only interpolation is the fixed legacy-offset literal; values bind as params
            ),
            {"job_id": job_id, "limit": limit, "after_index": after_index, "legacy_offset": legacy_offset},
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


async def count_results(job_id: str, *, session: AsyncSession | None = None) -> int:
    """Count all item result rows for a job."""
    db = await get_database()
    async with session_scope(db, session) as session:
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


async def count_item_statuses(job_id: str, *, session: AsyncSession | None = None) -> dict[str, int]:
    """Count job items by status for checkpoint-aware finalization."""
    db = await get_database()
    async with session_scope(db, session) as session:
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


async def get_job(job_id: str, *, session: AsyncSession | None = None) -> dict[str, Any] | None:
    """
    Get a job by ID with its request payload.

    Args:
        job_id: The job ID to fetch

    Returns:
        Job dict with request_payload, or None if not found
    """
    db = await get_database()
    async with session_scope(db, session) as session:
        result = await session.execute(
            sa.text(
                """
                SELECT id, created_by_user_id, status,
                       total_items, processed_items, created_at,
                       started_at, claim_started_at, heartbeat_at,
                       lease_expires_at, completed_at, error, metadata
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
