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
from datetime import datetime, timedelta, timezone
import json
import time
from typing import Any
from uuid import uuid4

from sqlalchemy import text

from framework.context.tool_context import service_principal_context
from framework.database.connection import get_async_session, tenant_context
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import MetricsClient
from framework.utils.scheduled_job_time import calculate_next_run

logger = get_logger()
_metrics = MetricsClient.get()

JobHandler = Callable[[str, dict[str, Any]], Coroutine[Any, Any, dict[str, Any] | None]]

_HANDLERS: dict[str, JobHandler] = {}
CLAIM_LIMIT = 10
HANDLER_TIMEOUT_SECONDS = 900
STALE_EXECUTION_AFTER_SECONDS = HANDLER_TIMEOUT_SECONDS + 300
POLL_TENANT_TIMEOUT_SECONDS = (HANDLER_TIMEOUT_SECONDS * CLAIM_LIMIT) + 60
STALE_QUEUED_EXECUTION_AFTER_SECONDS = POLL_TENANT_TIMEOUT_SECONDS + 300


def register_job_handler(job_type: str, handler: JobHandler) -> None:
    existing = _HANDLERS.get(job_type)
    if existing is handler:
        return
    if existing is not None:
        raise ValueError(f"scheduled job handler {job_type!r} is already registered")
    _HANDLERS[job_type] = handler


def _normalize_scheduled_run_at(scheduled_run_at: datetime) -> datetime:
    if scheduled_run_at.tzinfo is None:
        return scheduled_run_at.replace(tzinfo=timezone.utc)
    return scheduled_run_at.astimezone(timezone.utc)


def _build_execution_key(job_id: str, scheduled_run_at: datetime) -> str:
    scheduled_utc = _normalize_scheduled_run_at(scheduled_run_at)
    return f"{job_id}:{scheduled_utc.isoformat(timespec='seconds')}"


FUNDER_RECOVERY_JOB_TYPES = frozenset(
    {"funder_reservation_recovery", "funder_settlement_delivery", "funder_hourly_reconciliation"}
)
REPORTING_JOB_TYPES = frozenset({"usage_summary_daily"})


async def _claim_due_jobs(
    tenant_id: str, *, limit: int = 10, funder_recovery: bool = False, reporting_only: bool = False
) -> list[dict[str, Any]]:
    """Atomically claim due jobs by scheduled occurrence.

    The scheduled job row is locked, an execution row is inserted with a key
    derived from the claimed ``next_run_at`` occurrence, and ``next_run_at`` is
    advanced in the same transaction before the handler runs. This intentionally
    keeps the previous best-effort periodic policy: handler failures record a
    failed execution for the occurrence and do not retry that same fire time.
    """
    if limit < 1:
        raise ValueError("limit must be >= 1")
    if funder_recovery and reporting_only:
        raise ValueError("funder_recovery and reporting_only are mutually exclusive")

    # Reporting remains in the general lane for existing deployments. The
    # explicit reporting-only mode shares atomic occurrence claims with it.
    if reporting_only:
        registered_job_types = sorted(_HANDLERS.keys() & REPORTING_JOB_TYPES)
    else:
        registered_job_types = sorted(
            name for name in _HANDLERS if (name in FUNDER_RECOVERY_JOB_TYPES) == funder_recovery
        )
    if not registered_job_types:
        return []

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
                      AND job_type = ANY(CAST(:registered_job_types AS text[]))
                    ORDER BY next_run_at ASC
                    LIMIT :limit
                    FOR UPDATE SKIP LOCKED
                    """
                ),
                {
                    "tenant_id": tenant_id,
                    "now": now,
                    "limit": limit,
                    "registered_job_types": registered_job_types,
                },
            )
            due_jobs = [dict(row) for row in result.mappings().all()]

            for job in due_jobs:
                job_id = str(job["id"])
                schedule = job["schedule"]
                tz = job.get("timezone") or "UTC"
                raw_scheduled_run_at = job["scheduled_run_at"]
                if raw_scheduled_run_at is None:
                    logger.warning(
                        f"Skipping scheduled job {job_id} with null next_run_at (tenant {tenant_id})",
                        event="worker.scheduled.null_next_run_at",
                        data={"tenant_id": tenant_id, "job_id": job_id},
                    )
                    continue
                scheduled_run_at = _normalize_scheduled_run_at(raw_scheduled_run_at)
                next_run = calculate_next_run(schedule, tz)
                execution_key = _build_execution_key(job_id, scheduled_run_at)
                exec_id = str(uuid4())

                insert_result = await session.execute(
                    text(
                        """
                        INSERT INTO scheduled_job_executions
                            (id, job_id, tenant_id, execution_key, status, started_at)
                        VALUES
                            (:id, :job_id, :tenant_id, :execution_key, 'queued', now())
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

                advance_result = await session.execute(
                    text(
                        """
                        UPDATE scheduled_jobs
                        SET next_run_at = :next_run,
                            updated_at = now()
                        WHERE id = :id
                          AND tenant_id = :tenant_id
                          AND active = true
                          AND next_run_at = :scheduled_run_at
                        """
                    ),
                    {
                        "id": job_id,
                        "tenant_id": tenant_id,
                        "next_run": next_run,
                        "scheduled_run_at": scheduled_run_at,
                    },
                )
                if advance_result.rowcount != 1:
                    logger.warning(
                        f"Failed to advance scheduled job {job_id} while claiming occurrence {execution_key}",
                        event="worker.scheduled.claim_advance_mismatch",
                        data={"tenant_id": tenant_id, "job_id": job_id, "execution_key": execution_key},
                    )
                    raise RuntimeError("Scheduled job changed before its due occurrence could be claimed")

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


async def reap_stale_executions(
    tenant_id: str,
    *,
    stale_after_seconds: int = STALE_EXECUTION_AFTER_SECONDS,
    stale_queued_after_seconds: int = STALE_QUEUED_EXECUTION_AFTER_SECONDS,
    job_types: frozenset[str] | None = None,
) -> int:
    """Mark orphaned queued/running executions failed so crashes do not leave them forever-active."""
    if stale_after_seconds <= 0:
        raise ValueError("stale_after_seconds must be > 0")
    if stale_queued_after_seconds <= 0:
        raise ValueError("stale_queued_after_seconds must be > 0")
    now = datetime.now(timezone.utc)
    running_cutoff = now - timedelta(seconds=stale_after_seconds)
    queued_cutoff = now - timedelta(seconds=stale_queued_after_seconds)
    async with get_async_session() as session:
        result = await session.execute(
            text(
                """
                UPDATE scheduled_job_executions
                SET status = 'failed',
                    completed_at = now(),
                    error = :error
                WHERE tenant_id = :tenant_id
                  AND (
                    CAST(:job_types AS text[]) IS NULL OR job_id IN (
                        SELECT id FROM scheduled_jobs
                        WHERE tenant_id = :tenant_id AND job_type = ANY(CAST(:job_types AS text[]))
                    )
                  )
                  AND (
                    (status = 'running' AND started_at < :running_cutoff)
                    OR (status = 'queued' AND started_at < :queued_cutoff)
                  )
                """
            ),
            {
                "tenant_id": tenant_id,
                "job_types": sorted(job_types) if job_types is not None else None,
                "running_cutoff": running_cutoff,
                "queued_cutoff": queued_cutoff,
                "error": (
                    f"Execution marked failed after exceeding stale timeout "
                    f"(running={stale_after_seconds}s, queued={stale_queued_after_seconds}s)."
                ),
            },
        )
        await session.commit()
        return int(result.rowcount or 0)


def _jsonb_param(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


async def _complete_execution(exec_id: str, status: str, error: str | None = None, result_json: Any = None) -> None:
    async with get_async_session() as session:
        result = await session.execute(
            text(
                "UPDATE scheduled_job_executions "
                "SET status = :status, completed_at = now(), error = :error, "
                "result_json = CAST(:result_json AS jsonb) "
                "WHERE id = :id AND status = 'running'"
            ),
            {"id": exec_id, "status": status, "error": error, "result_json": _jsonb_param(result_json)},
        )
        await session.commit()
        if not result.rowcount:
            logger.warning(
                f"Scheduled job execution {exec_id} was not completed because it is no longer running",
                event="worker.scheduled.complete_not_running",
                data={"execution_id": exec_id, "status": status},
            )


async def _mark_execution_started(exec_id: str) -> bool:
    async with get_async_session() as session:
        result = await session.execute(
            text(
                "UPDATE scheduled_job_executions "
                "SET status = 'running', started_at = now() "
                "WHERE id = :id AND status = 'queued'"
            ),
            {"id": exec_id},
        )
        await session.commit()
        started = bool(result.rowcount)
        if not started:
            logger.warning(
                f"Scheduled job execution {exec_id} could not be marked started",
                event="worker.scheduled.start_not_running",
                data={"execution_id": exec_id},
            )
        return started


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


async def _warn_catalog_drift(tenant_id: str) -> None:
    """Emit one WARN + counter when catalog job types are missing or inactive."""
    from framework.services.scheduled_job_service import find_catalog_drift

    try:
        drift = await find_catalog_drift(tenant_id)
    except Exception:
        logger.error(
            f"Scheduled job catalog drift check failed for tenant {tenant_id}",
            event="worker.scheduled.catalog_drift_check_failed",
            data={"tenant_id": tenant_id},
            exc_info=True,
        )
        return

    if not drift:
        return

    logger.warning(
        f"Scheduled job catalog drift for tenant {tenant_id}: "
        + ", ".join(f"{item['job_type']} ({item['reason']})" for item in drift),
        event="worker.scheduled.catalog_drift",
        data={
            "tenant_id": tenant_id,
            "drift": drift,
            "drift_count": len(drift),
        },
    )
    _metrics.increment(
        "worker.scheduled.catalog_drift",
        tags=[f"tenant:{tenant_id}"],
    )


async def poll_tenant(tenant_id: str, *, funder_recovery: bool = False, reporting_only: bool = False) -> None:
    if funder_recovery and reporting_only:
        raise ValueError("funder_recovery and reporting_only are mutually exclusive")
    async with tenant_context(tenant_id):
        await _warn_catalog_drift(tenant_id)

        reaped = (
            await reap_stale_executions(tenant_id, job_types=REPORTING_JOB_TYPES)
            if reporting_only
            else await reap_stale_executions(tenant_id)
        )
        if reaped:
            logger.warning(f"Reaped {reaped} stale scheduled job execution(s) for tenant {tenant_id}")

        if reporting_only:
            claimed_jobs = await _claim_due_jobs(tenant_id, limit=1, reporting_only=True)
        elif funder_recovery:
            claimed_jobs = await _claim_due_jobs(tenant_id, limit=2, funder_recovery=True)
        else:
            claimed_jobs = await _claim_due_jobs(tenant_id, limit=CLAIM_LIMIT)
        if not claimed_jobs:
            return

        logger.info(f"Claimed {len(claimed_jobs)} due scheduled job occurrence(s) for tenant {tenant_id}")

        for job in claimed_jobs:
            job_id = str(job["id"])
            job_type = job["job_type"]
            exec_id = job["execution_id"]
            execution_key = job["execution_key"]

            if not await _mark_execution_started(exec_id):
                continue

            raw_config = job.get("config_json")
            if raw_config is None:
                config = {}
            elif isinstance(raw_config, dict):
                config = raw_config
            else:
                await _complete_execution(
                    exec_id,
                    "failed",
                    error=f"Scheduled job config_json must be an object, got {type(raw_config).__name__}",
                )
                continue

            handler = _HANDLERS.get(job_type)
            if not handler:
                logger.warning(f"No handler for scheduled job type {job_type} (tenant {tenant_id})")
                await _complete_execution(exec_id, "failed", error=f"No handler registered for job type {job_type}")
                continue

            start_ms = time.monotonic_ns() // 1_000_000
            error_msg: str | None = None
            result: dict[str, Any] | None = None

            # Extension handlers may call tenant-scoped external services through the
            # tool-context principal, independently of the DB-routing ``tenant_context``
            # above. Run every handler as a tenant-scoped service principal;
            # ``service_principal_context`` restores the prior tool context on exit and
            # leaves the database-routing tenant untouched.
            try:
                with service_principal_context(tenant_id):
                    handler_result = await asyncio.wait_for(handler(tenant_id, config), timeout=HANDLER_TIMEOUT_SECONDS)
                if handler_result is not None and not isinstance(handler_result, dict):
                    raise TypeError(
                        f"Scheduled job handler must return dict or None, got {type(handler_result).__name__}"
                    )
                _jsonb_param(handler_result)
                result = handler_result
            except asyncio.TimeoutError:
                error_msg = f"Handler timed out after {HANDLER_TIMEOUT_SECONDS}s"
                result = {
                    "failure_type": "handler_timeout",
                    "timeout_seconds": HANDLER_TIMEOUT_SECONDS,
                }
                logger.error(f"Scheduled job {job_type} timed out (tenant {tenant_id}, key {execution_key})")
            except Exception as e:
                error_msg = str(e)
                result = None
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
