# pyright: reportOptionalMemberAccess=false
"""
Scheduled Job Worker for AgentFlow.

Polls for due scheduled jobs and executes their registered handlers.
Designed to run as a background task in the lifespan loop,
iterating across tenants like the batch worker does.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from datetime import datetime, timezone
import time
from typing import Any
from uuid import uuid4

from croniter import croniter
from sqlalchemy import text

from framework.database.connection import get_async_session, tenant_context
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import MetricsClient

logger = get_logger()
_metrics = MetricsClient.get()

JobHandler = Callable[[str, dict[str, Any]], Coroutine[Any, Any, dict[str, Any] | None]]

_HANDLERS: dict[str, JobHandler] = {}


def register_job_handler(job_type: str, handler: JobHandler) -> None:
    _HANDLERS[job_type] = handler


def _normalize_scheduled_run_at(scheduled_run_at: datetime) -> datetime:
    if scheduled_run_at.tzinfo is None:
        return scheduled_run_at.replace(tzinfo=timezone.utc)
    return scheduled_run_at.astimezone(timezone.utc)


def _build_execution_key(job_id: str, scheduled_run_at: datetime) -> str:
    scheduled_utc = _normalize_scheduled_run_at(scheduled_run_at)
    return f"{job_id}:{scheduled_utc.isoformat(timespec='seconds')}"


def _calculate_next_run(schedule: str, tz: str) -> datetime:
    """Return the next cron occurrence after now, preserving best-effort periodic semantics."""
    from zoneinfo import ZoneInfo

    local_tz = ZoneInfo(tz) if tz and tz != "UTC" else timezone.utc
    now_local = datetime.now(local_tz)
    cron = croniter(schedule, now_local)
    return cron.get_next(datetime).astimezone(timezone.utc)


async def _claim_due_jobs(tenant_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
    """Atomically claim due jobs by scheduled occurrence.

    The scheduled job row is locked, an execution row is inserted with a key
    derived from the claimed ``next_run_at`` occurrence, and ``next_run_at`` is
    advanced in the same transaction before the handler runs. This intentionally
    keeps the previous best-effort periodic policy: handler failures record a
    failed execution for the occurrence and do not retry that same fire time.
    """
    if limit < 1:
        raise ValueError("limit must be >= 1")

    now = datetime.now(timezone.utc)
    claimed_jobs: list[dict[str, Any]] = []

    async with get_async_session() as session:
        try:
            result = await session.execute(
                text(
                    """
                    SELECT id, job_type, schedule, timezone, config_json, next_run_at AS scheduled_run_at
                    FROM scheduled_jobs
                    WHERE tenant_id = :tenant_id
                      AND active = true
                      AND next_run_at <= :now
                    ORDER BY next_run_at ASC
                    LIMIT :limit
                    FOR UPDATE SKIP LOCKED
                    """
                ),
                {"tenant_id": tenant_id, "now": now, "limit": limit},
            )
            due_jobs = [dict(row) for row in result.mappings().all()]

            for job in due_jobs:
                job_id = str(job["id"])
                schedule = job["schedule"]
                tz = job.get("timezone") or "UTC"
                scheduled_run_at = _normalize_scheduled_run_at(job["scheduled_run_at"])
                next_run = _calculate_next_run(schedule, tz)
                execution_key = _build_execution_key(job_id, scheduled_run_at)
                exec_id = str(uuid4())

                insert_result = await session.execute(
                    text(
                        """
                        INSERT INTO scheduled_job_executions
                            (id, job_id, tenant_id, execution_key, status, started_at)
                        VALUES
                            (:id, :job_id, :tenant_id, :execution_key, 'running', now())
                        ON CONFLICT (execution_key) DO NOTHING
                        RETURNING id
                        """
                    ),
                    {
                        "id": exec_id,
                        "job_id": job_id,
                        "tenant_id": tenant_id,
                        "execution_key": execution_key,
                    },
                )
                inserted = insert_result.first()

                await session.execute(
                    text("UPDATE scheduled_jobs SET next_run_at = :next_run, updated_at = now() WHERE id = :id"),
                    {"id": job_id, "next_run": next_run},
                )

                if not inserted:
                    logger.info(f"Skipping duplicate execution for job {job_id} (key {execution_key})")
                    continue

                job["id"] = job_id
                job["timezone"] = tz
                job["scheduled_run_at"] = scheduled_run_at
                job["execution_key"] = execution_key
                job["execution_id"] = inserted[0]
                claimed_jobs.append(job)

            await session.commit()
            return claimed_jobs
        except Exception:
            await session.rollback()
            raise


async def _complete_execution(exec_id: str, status: str, error: str | None = None, result_json: Any = None) -> None:
    async with get_async_session() as session:
        await session.execute(
            text(
                "UPDATE scheduled_job_executions "
                "SET status = :status, completed_at = now(), error = :error, result_json = :result_json "
                "WHERE id = :id"
            ),
            {"id": exec_id, "status": status, "error": error, "result_json": result_json},
        )
        await session.commit()


async def _update_job_after_run(job_id: str, duration_ms: int, error: str | None = None) -> None:
    async with get_async_session() as session:
        await session.execute(
            text(
                "UPDATE scheduled_jobs "
                "SET last_run_at = now(), "
                "last_duration_ms = :duration_ms, last_error = :error, updated_at = now() "
                "WHERE id = :id"
            ),
            {
                "id": job_id,
                "duration_ms": duration_ms,
                "error": error,
            },
        )
        await session.commit()


async def poll_tenant(tenant_id: str) -> None:
    async with tenant_context(tenant_id):
        claimed_jobs = await _claim_due_jobs(tenant_id)
        if not claimed_jobs:
            return

        logger.info(f"Claimed {len(claimed_jobs)} due scheduled job occurrence(s) for tenant {tenant_id}")

        for job in claimed_jobs:
            job_id = str(job["id"])
            job_type = job["job_type"]
            config = job.get("config_json") or {}
            exec_id = job["execution_id"]
            execution_key = job["execution_key"]

            handler = _HANDLERS.get(job_type)
            if not handler:
                logger.warning(f"No handler for scheduled job type {job_type} (tenant {tenant_id})")
                await _complete_execution(exec_id, "failed", error=f"No handler registered for job type {job_type}")
                continue

            start_ms = time.monotonic_ns() // 1_000_000
            error_msg: str | None = None
            result: dict[str, Any] | None = None

            try:
                result = await asyncio.wait_for(handler(tenant_id, config), timeout=300)
            except asyncio.TimeoutError:
                error_msg = "Handler timed out after 300s"
                logger.error(f"Scheduled job {job_type} timed out (tenant {tenant_id}, key {execution_key})")
            except Exception as e:
                error_msg = str(e)
                logger.error(
                    f"Scheduled job {job_type} failed (tenant {tenant_id}, key {execution_key}): {e}",
                    exc_info=True,
                )

            duration_ms = (time.monotonic_ns() // 1_000_000) - start_ms
            status = "completed" if error_msg is None else "failed"

            await _complete_execution(exec_id, status, error=error_msg, result_json=result)
            await _update_job_after_run(job_id, duration_ms, error=error_msg)

            tags = [f"tenant:{tenant_id}", f"job_type:{job_type}", f"status:{status}"]
            _metrics.increment("worker.scheduled.jobs_executed", tags=tags)
            _metrics.histogram("worker.scheduled.job_duration_ms", duration_ms, tags=tags)
