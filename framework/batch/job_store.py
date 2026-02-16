"""
Batch job store for LLM operations.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable
import sqlalchemy as sa

from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


@dataclass(frozen=True)
class JobMetadata:
    """Lightweight wrapper for metadata stored with each job."""

    operation: str | None = None
    config: dict[str, Any] | None = None
    tenant_id: str | None = None

    def to_json(self) -> str:
        payload = {
            "operation": self.operation,
            "config": self.config or {},
            "tenant_id": self.tenant_id,
        }
        return json.dumps(payload)


async def create_job(
    job_id: str,
    user_id: str | None,
    items: Iterable[dict[str, Any]],
    metadata: JobMetadata,
) -> None:
    """Insert a job row and associated items."""

    item_list = list(items)

    db = await get_database()
    async with db.async_session_factory() as session:
        try:
            await session.execute(
                sa.text(
                    """
                    INSERT INTO batch_jobs (
                        job_id,
                        created_by_user_id,
                        status,
                        total_items,
                        processed_items,
                        metadata,
                        created_at
                    ) VALUES (
                        :job_id,
                        :user_id,
                        'queued',
                        :total,
                        0,
                        :metadata,
                        :created
                    )
                    """
                ),
                {
                    "job_id": job_id,
                    "user_id": user_id,
                    "total": len(item_list),
                    "metadata": metadata.to_json(),
                    "created": datetime.now(timezone.utc),
                },
            )

            for index, item in enumerate(item_list):
                await session.execute(
                    sa.text(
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
                    ),
                    {
                        "job_id": job_id,
                        "index": index,
                        "data": json.dumps(item),
                    },
                )

            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def mark_processing(job_id: str) -> bool:
    """Set job status to processing when still queued."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET status = 'processing',
                    started_at = :now
                WHERE job_id = :job_id
                  AND status = 'queued'
                """
            ),
            {"job_id": job_id, "now": datetime.now(timezone.utc)},
        )
        await session.commit()
        return (result.rowcount or 0) > 0


async def mark_completed(job_id: str) -> bool:
    """Mark job as completed when still processing."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET status = 'completed',
                    completed_at = :now
                WHERE job_id = :job_id
                  AND status = 'processing'
                """
            ),
            {"job_id": job_id, "now": datetime.now(timezone.utc)},
        )
        await session.commit()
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
                    completed_at = :now
                WHERE job_id = :job_id
                  AND status = 'processing'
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
                        completed_at = :now
                    WHERE job_id = :job_id
                      AND status IN ('queued', 'processing')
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
                      AND status = 'pending'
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
                    WHERE job_id = :job_id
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
            for record in results:
                payload = {
                    "job_id": job_id,
                    "index": record["index"],
                    "now": datetime.now(timezone.utc),
                }

                if record["success"]:
                    # Store dict as JSON string for JSONB column
                    result_value = record.get("result")
                    result_json = json.dumps(result_value) if result_value is not None else None
                    await session.execute(
                        sa.text(
                            """
                            UPDATE batch_job_items
                            SET status = 'completed',
                                result = CAST(:result AS jsonb),
                                processed_at = :now
                            WHERE job_id = :job_id
                              AND item_index = :index
                              AND status IN ('pending', 'processing')
                            """
                        ),
                        {"job_id": job_id, "index": record["index"], "result": result_json, "now": payload["now"]},
                    )
                else:
                    payload["error"] = record.get("error")
                    await session.execute(
                        sa.text(
                            """
                            UPDATE batch_job_items
                            SET status = 'failed',
                                error = :error,
                                processed_at = :now
                            WHERE job_id = :job_id
                              AND item_index = :index
                              AND status IN ('pending', 'processing')
                            """
                        ),
                        payload,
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
            processed = int(processed_result.scalar() or 0)

            await session.execute(
                sa.text(
                    """
                    UPDATE batch_jobs
                    SET processed_items = :processed
                    WHERE job_id = :job_id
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
                SELECT job_id, created_by_user_id, status,
                       total_items, processed_items, created_at,
                       started_at, completed_at, error, metadata
                FROM batch_jobs
                WHERE job_id = :job_id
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
        item_data = row.item_data if isinstance(row.item_data, dict) else json.loads(row.item_data)
        result_data = (
            row.result
            if isinstance(row.result, dict)
            else json.loads(row.result)
            if row.result
            else None
        )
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
                SELECT job_id, created_by_user_id, status,
                       total_items, processed_items, created_at,
                       started_at, completed_at, error, metadata
                FROM batch_jobs
                WHERE job_id = :job_id
                """
            ),
            {"job_id": job_id},
        )
        row = result.first()
        if not row:
            return None
        
        job = dict(row._mapping)
        
        # Parse metadata to get request payload
        metadata = job.get("metadata")
        if metadata:
            if isinstance(metadata, str):
                metadata = json.loads(metadata)
            job["request_payload"] = metadata.get("config", {})
        
        return job


async def get_pending_jobs(
    tenant_id: str | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """
    Get pending (queued) jobs, optionally filtered by tenant.
    
    Args:
        tenant_id: Optional tenant scope for queued jobs
        limit: Maximum number of jobs to return
        
    Returns:
        List of pending job dicts
    """
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT job_id, created_by_user_id, status,
                       total_items, processed_items, created_at,
                       started_at, completed_at, error, metadata
                FROM batch_jobs
                WHERE status = 'queued'
                ORDER BY created_at ASC
                LIMIT :limit
                """
            ),
            {"limit": limit},
        )
        
        rows = result.fetchall()
        jobs = []
        for row in rows:
            job = dict(row._mapping)
            # Parse metadata to get request payload
            metadata = job.get("metadata")
            if metadata:
                if isinstance(metadata, str):
                    metadata = json.loads(metadata)
            if tenant_id is not None:
                metadata_tenant_id = metadata.get("tenant_id") if isinstance(metadata, dict) else None
                if metadata_tenant_id != tenant_id:
                    logger.warning(
                        "Skipping queued batch job outside tenant scope",
                        extra={
                            "job_id": job.get("job_id"),
                            "worker_tenant_id": tenant_id,
                            "job_tenant_id": metadata_tenant_id,
                        },
                    )
                    continue
            if metadata:
                job["request_payload"] = metadata.get("config", {})
            jobs.append(job)
        
        return jobs


__all__ = [
    "JobMetadata",
    "create_job",
    "mark_processing",
    "mark_completed",
    "mark_failed",
    "mark_cancelled",
    "save_results",
    "get_status",
    "get_results",
    "get_job",
    "get_pending_jobs",
]
