"""
Scheduled Job Worker for AgentFlow.

Polls for due scheduled jobs and executes their registered handlers.
Designed to run as a background task in the lifespan loop,
iterating across tenants like the batch worker does.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any, Callable, Coroutine
from uuid import uuid4

from croniter import croniter
from sqlalchemy import text

from framework.database.connection import get_async_session
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

JobHandler = Callable[[str, dict[str, Any]], Coroutine[Any, Any, dict[str, Any] | None]]

_HANDLERS: dict[str, JobHandler] = {}


def register_job_handler(job_type: str, handler: JobHandler) -> None:
    _HANDLERS[job_type] = handler


async def _get_due_jobs(tenant_id: str) -> list[dict[str, Any]]:
    async with get_async_session() as session:
        result = await session.execute(
            text(
                "SELECT id, job_type, schedule, timezone, config_json "
                "FROM scheduled_jobs "
                "WHERE tenant_id = :tenant_id AND active = true AND next_run_at <= now() "
                "ORDER BY next_run_at ASC "
                "LIMIT 10"
            ),
            {"tenant_id": tenant_id},
        )
        rows = result.mappings().all()
        return [dict(row) for row in rows]


async def _create_execution(job_id: str, tenant_id: str, execution_key: str) -> str | None:
    """Insert an execution row and return its id, or None if the key already exists (duplicate)."""
    exec_id = str(uuid4())
    async with get_async_session() as session:
        result = await session.execute(
            text(
                "INSERT INTO scheduled_job_executions "
                "(id, job_id, tenant_id, execution_key, status, started_at) "
                "VALUES (:id, :job_id, :tenant_id, :execution_key, 'running', now()) "
                "ON CONFLICT (execution_key) DO NOTHING "
                "RETURNING id"
            ),
            {
                "id": exec_id,
                "job_id": job_id,
                "tenant_id": tenant_id,
                "execution_key": execution_key,
            },
        )
        row = result.first()
        await session.commit()
    return row[0] if row else None


async def _complete_execution(
    exec_id: str, status: str, error: str | None = None, result_json: Any = None
) -> None:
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


async def _update_job_after_run(
    job_id: str, schedule: str, tz: str, duration_ms: int, error: str | None = None
) -> None:
    from zoneinfo import ZoneInfo

    local_tz = ZoneInfo(tz) if tz and tz != "UTC" else timezone.utc
    now_local = datetime.now(local_tz)
    cron = croniter(schedule, now_local)
    next_run = cron.get_next(datetime).astimezone(timezone.utc)

    async with get_async_session() as session:
        await session.execute(
            text(
                "UPDATE scheduled_jobs "
                "SET last_run_at = now(), next_run_at = :next_run, "
                "last_duration_ms = :duration_ms, last_error = :error, updated_at = now() "
                "WHERE id = :id"
            ),
            {
                "id": job_id,
                "next_run": next_run,
                "duration_ms": duration_ms,
                "error": error,
            },
        )
        await session.commit()


async def poll_tenant(tenant_id: str) -> None:
    due_jobs = await _get_due_jobs(tenant_id)
    if not due_jobs:
        return

    logger.info("Found %d due scheduled job(s) for tenant %s", len(due_jobs), tenant_id)

    for job in due_jobs:
        job_id = str(job["id"])
        job_type = job["job_type"]
        schedule = job["schedule"]
        tz = job.get("timezone", "UTC")
        config = job.get("config_json") or {}

        handler = _HANDLERS.get(job_type)
        if not handler:
            logger.warning("No handler for scheduled job type %s (tenant %s)", job_type, tenant_id)
            continue

        execution_key = f"{job_id}:{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M')}"
        exec_id = await _create_execution(job_id, tenant_id, execution_key)
        if exec_id is None:
            logger.info("Skipping duplicate execution for job %s (key %s)", job_id, execution_key)
            continue

        start_ms = time.monotonic_ns() // 1_000_000
        error_msg: str | None = None
        result: dict[str, Any] | None = None

        try:
            result = await asyncio.wait_for(handler(tenant_id, config), timeout=300)
        except asyncio.TimeoutError:
            error_msg = "Handler timed out after 300s"
            logger.error("Scheduled job %s timed out (tenant %s)", job_type, tenant_id)
        except Exception as e:
            error_msg = str(e)
            logger.error("Scheduled job %s failed (tenant %s): %s", job_type, tenant_id, e, exc_info=True)

        duration_ms = (time.monotonic_ns() // 1_000_000) - start_ms
        status = "completed" if error_msg is None else "failed"

        await _complete_execution(exec_id, status, error=error_msg, result_json=result)
        await _update_job_after_run(job_id, schedule, tz, duration_ms, error=error_msg)


async def seed_default_jobs(tenant_id: str) -> None:
    """Seed default scheduled jobs for a tenant if they don't exist."""
    defaults = [
        {
            "job_type": "account_summary_refresh",
            "schedule": "0 */4 * * *",
            "timezone": "UTC",
        },
        {
            "job_type": "account_news_refresh",
            "schedule": "0 6 * * *",
            "timezone": "UTC",
        },
    ]

    async with get_async_session() as session:
        for job_def in defaults:
            result = await session.execute(
                text(
                    "SELECT id FROM scheduled_jobs "
                    "WHERE tenant_id = :tenant_id AND job_type = :job_type"
                ),
                {"tenant_id": tenant_id, "job_type": job_def["job_type"]},
            )
            if result.first():
                continue

            now = datetime.now(timezone.utc)
            cron = croniter(job_def["schedule"], now)
            next_run = cron.get_next(datetime)

            await session.execute(
                text(
                    "INSERT INTO scheduled_jobs (id, tenant_id, job_type, schedule, timezone, next_run_at) "
                    "VALUES (:id, :tenant_id, :job_type, :schedule, :timezone, :next_run_at)"
                ),
                {
                    "id": str(uuid4()),
                    "tenant_id": tenant_id,
                    "job_type": job_def["job_type"],
                    "schedule": job_def["schedule"],
                    "timezone": job_def["timezone"],
                    "next_run_at": next_run,
                },
            )
        await session.commit()

    logger.info("Seeded default scheduled jobs for tenant %s", tenant_id)
