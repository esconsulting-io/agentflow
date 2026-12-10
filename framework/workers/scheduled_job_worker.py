"""Scheduled job worker: claims due ``scheduled_jobs`` occurrences per tenant and runs their registered handlers.

Every lane runs ``poll_tenant`` for each tenant on its own loop: ``app.lifespan`` runs the general lane,
``run_funder_recovery_worker`` the funder-recovery lane, and ``scripts/run_reporting_worker.py`` the reporting lane.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum
import json
import time
from typing import TYPE_CHECKING, Any, NamedTuple, cast
from uuid import uuid4

from sqlalchemy import CursorResult, text

from framework.context.tool_context import service_principal_context
from framework.database.connection import tenant_context, tenant_write_scope
from framework.database.queue_claim import skip_locked_claim
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import MetricsClient
from framework.security.redaction import exception_log_data
from framework.utils.scheduled_job_time import calculate_next_run

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()
# Where this worker reports execution and drift metrics; tests install a recorder here.
metrics_client = MetricsClient.get()

JobHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any] | None]]

# The handler for each job type. Filled through ``register_job_handler`` at startup; tests scope their own.
# allow[ASYNC-3/module-global-state:import-time-registry]: filled by scheduled_job_handlers registration at startup
job_handlers: dict[str, JobHandler] = {}
CLAIM_LIMIT = 10
HANDLER_TIMEOUT_SECONDS = 900
STALE_EXECUTION_AFTER_SECONDS = HANDLER_TIMEOUT_SECONDS + 300
POLL_TENANT_TIMEOUT_SECONDS = (HANDLER_TIMEOUT_SECONDS * CLAIM_LIMIT) + 60
STALE_QUEUED_EXECUTION_AFTER_SECONDS = POLL_TENANT_TIMEOUT_SECONDS + 300

FUNDER_RECOVERY_JOB_TYPES = frozenset({"funder_reservation_recovery", "funder_hourly_reconciliation"})
REPORTING_JOB_TYPES = frozenset({"usage_summary_daily", "provider_cost_reconciliation_daily", "prompt_composition"})


class ScheduledJobLane(StrEnum):
    """Which job types one poll claims and reaps.

    ``GENERAL`` covers every type except funder recovery, reporting included. ``FUNDER_RECOVERY`` covers only the
    funder recovery types. ``REPORTING`` covers only the reporting types, one occurrence at a time; it shares
    occurrence claims with ``GENERAL``, so the two never run the same occurrence twice.
    """

    GENERAL = "general"
    FUNDER_RECOVERY = "funder_recovery"
    REPORTING = "reporting"


class _LaneJobTypes(NamedTuple):
    """A lane covers ``job_types`` when ``member`` is true, and every other type when it is false."""

    job_types: frozenset[str]
    member: bool

    def covers(self, job_type: str) -> bool:
        return (job_type in self.job_types) == self.member


_LANE_JOB_TYPES: dict[ScheduledJobLane, _LaneJobTypes] = {
    ScheduledJobLane.GENERAL: _LaneJobTypes(FUNDER_RECOVERY_JOB_TYPES, member=False),
    ScheduledJobLane.FUNDER_RECOVERY: _LaneJobTypes(FUNDER_RECOVERY_JOB_TYPES, member=True),
    ScheduledJobLane.REPORTING: _LaneJobTypes(REPORTING_JOB_TYPES, member=True),
}

_LANE_CLAIM_LIMITS: dict[ScheduledJobLane, int] = {
    ScheduledJobLane.GENERAL: CLAIM_LIMIT,
    ScheduledJobLane.FUNDER_RECOVERY: 2,
    ScheduledJobLane.REPORTING: 1,
}


def register_job_handler(job_type: str, handler: JobHandler) -> None:
    existing = job_handlers.get(job_type)
    if existing is handler:
        return
    if existing is not None:
        raise ValueError(f"scheduled job handler {job_type!r} is already registered")
    job_handlers[job_type] = handler


def _build_execution_key(job_id: str, scheduled_run_at: datetime) -> str:
    if scheduled_run_at.tzinfo is None:
        raise ValueError("scheduled_run_at must be timezone-aware")
    scheduled_utc = scheduled_run_at.astimezone(timezone.utc)
    return f"{job_id}:{scheduled_utc.isoformat(timespec='seconds')}"


async def _claim_due_jobs(
    tenant_id: str, *, lane: ScheduledJobLane = ScheduledJobLane.GENERAL, session: AsyncSession | None = None
) -> list[dict[str, Any]]:
    """Atomically claim due jobs by scheduled occurrence.

    The scheduled job row is locked, an execution row is inserted with a key
    derived from the claimed ``next_run_at`` occurrence, and ``next_run_at`` is
    advanced in the same transaction before the handler runs. Claims are
    best-effort per occurrence: a handler failure records a failed execution
    for that occurrence, and the same fire time is never retried. The worker
    passes no ``session``, so the claim commits before any handler runs.
    """
    lane_job_types = _LANE_JOB_TYPES[lane]
    registered_job_types = sorted(name for name in job_handlers if lane_job_types.covers(name))
    if not registered_job_types:
        return []

    now = datetime.now(timezone.utc)
    claimed_jobs: list[dict[str, Any]] = []

    async with tenant_write_scope(session) as scoped:
        result = await scoped.execute(
            skip_locked_claim(
                """
                SELECT id, job_type, schedule, timezone, config_json, next_run_at AS scheduled_run_at
                FROM scheduled_jobs
                WHERE active = true
                  AND next_run_at <= :now
                  AND job_type = ANY(CAST(:registered_job_types AS text[]))
                ORDER BY next_run_at ASC
                LIMIT :limit
                FOR UPDATE SKIP LOCKED
                """
            ),
            {
                "now": now,
                "limit": _LANE_CLAIM_LIMITS[lane],
                "registered_job_types": registered_job_types,
            },
        )
        due_jobs = [dict(row) for row in result.mappings().all()]

        for job in due_jobs:
            job_id = str(job["id"])
            scheduled_run_at: datetime = job["scheduled_run_at"]
            next_run = calculate_next_run(job["schedule"], job["timezone"])
            execution_key = _build_execution_key(job_id, scheduled_run_at)

            insert_result = await scoped.execute(
                text(
                    """
                    INSERT INTO scheduled_job_executions
                        (id, job_id, execution_key, status, started_at)
                    VALUES
                        (:id, :job_id, :execution_key, 'queued', now())
                    ON CONFLICT (execution_key) DO NOTHING
                    RETURNING id
                    """
                ),
                {
                    "id": str(uuid4()),
                    "job_id": job_id,
                    "execution_key": execution_key,
                },
            )
            inserted = insert_result.first()

            advance_result = await scoped.execute(
                text(
                    """
                    UPDATE scheduled_jobs
                    SET next_run_at = :next_run,
                        updated_at = now()
                    WHERE id = :id
                      AND active = true
                      AND next_run_at = :scheduled_run_at
                    """
                ),
                {
                    "id": job_id,
                    "next_run": next_run,
                    "scheduled_run_at": scheduled_run_at,
                },
            )
            if cast(CursorResult[Any], advance_result).rowcount != 1:
                logger.warning(
                    f"Failed to advance scheduled job {job_id} while claiming occurrence {execution_key}",
                    event="worker.scheduled.claim_advance_mismatch",
                    data={"tenant_id": tenant_id, "job_id": job_id, "execution_key": execution_key},
                )
                raise RuntimeError("Scheduled job changed before its due occurrence could be claimed")

            if not inserted:
                logger.info(
                    f"Skipping duplicate execution for job {job_id} (key {execution_key})",
                    event="worker.scheduled.duplicate_execution",
                    data={"tenant_id": tenant_id, "job_id": job_id, "execution_key": execution_key},
                )
                continue

            job["id"] = job_id
            job["execution_key"] = execution_key
            job["execution_id"] = inserted[0]
            claimed_jobs.append(job)

    return claimed_jobs


async def reap_stale_executions(
    *,
    lane: ScheduledJobLane,
    stale_after_seconds: int = STALE_EXECUTION_AFTER_SECONDS,
    stale_queued_after_seconds: int = STALE_QUEUED_EXECUTION_AFTER_SECONDS,
    session: AsyncSession | None = None,
) -> int:
    """Mark the lane's orphaned queued/running executions failed so crashes do not leave them forever-active."""
    if stale_after_seconds <= 0:
        raise ValueError("stale_after_seconds must be > 0")
    if stale_queued_after_seconds <= 0:
        raise ValueError("stale_queued_after_seconds must be > 0")
    now = datetime.now(timezone.utc)
    running_cutoff = now - timedelta(seconds=stale_after_seconds)
    queued_cutoff = now - timedelta(seconds=stale_queued_after_seconds)
    async with tenant_write_scope(session) as scoped:
        result = await scoped.execute(
            text(
                """
                UPDATE scheduled_job_executions
                SET status = 'failed',
                    completed_at = now(),
                    error = :error
                WHERE job_id IN (
                    SELECT id FROM scheduled_jobs
                    WHERE (job_type = ANY(CAST(:lane_job_types AS text[]))) = :lane_job_types_member
                  )
                  AND (
                    (status = 'running' AND started_at < :running_cutoff)
                    OR (status = 'queued' AND started_at < :queued_cutoff)
                  )
                """
            ),
            {
                "lane_job_types": sorted(_LANE_JOB_TYPES[lane].job_types),
                "lane_job_types_member": _LANE_JOB_TYPES[lane].member,
                "running_cutoff": running_cutoff,
                "queued_cutoff": queued_cutoff,
                "error": (
                    f"Execution marked failed after exceeding stale timeout "
                    f"(running={stale_after_seconds}s, queued={stale_queued_after_seconds}s)."
                ),
            },
        )
    return int(cast(CursorResult[Any], result).rowcount or 0)


def _jsonb_param(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


async def _complete_execution(
    exec_id: str,
    status: str,
    error: str | None = None,
    result_json: Any = None,
    *,
    session: AsyncSession | None = None,
) -> None:
    async with tenant_write_scope(session) as scoped:
        result = await scoped.execute(
            text(
                "UPDATE scheduled_job_executions "
                "SET status = :status, completed_at = now(), error = :error, "
                "result_json = CAST(:result_json AS jsonb) "
                "WHERE id = :id AND status = 'running'"
            ),
            {"id": exec_id, "status": status, "error": error, "result_json": _jsonb_param(result_json)},
        )
    if not cast(CursorResult[Any], result).rowcount:
        logger.warning(
            f"Scheduled job execution {exec_id} was not completed because it is no longer running",
            event="worker.scheduled.complete_not_running",
            data={"execution_id": exec_id, "status": status},
        )


async def _mark_execution_started(exec_id: str, *, session: AsyncSession | None = None) -> bool:
    async with tenant_write_scope(session) as scoped:
        result = await scoped.execute(
            text(
                "UPDATE scheduled_job_executions "
                "SET status = 'running', started_at = now() "
                "WHERE id = :id AND status = 'queued'"
            ),
            {"id": exec_id},
        )
    started = bool(cast(CursorResult[Any], result).rowcount)
    if not started:
        logger.warning(
            f"Scheduled job execution {exec_id} could not be marked started",
            event="worker.scheduled.start_not_queued",
            data={"execution_id": exec_id},
        )
    return started


async def _update_job_after_run(
    job_id: str, duration_ms: int, error: str | None = None, *, session: AsyncSession | None = None
) -> None:
    async with tenant_write_scope(session) as scoped:
        await scoped.execute(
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


@dataclass(frozen=True, slots=True)
class ScheduledJobExecutionStore:
    """The worker's reads and writes of due occurrences and their executions.

    ``poll_tenant`` goes through the module's ``execution_store``. Tests install another (often
    ``dataclasses.replace`` of the default with some operations faked) to drive the loop without a database.
    """

    claim_due_jobs: Callable[..., Awaitable[list[dict[str, Any]]]]
    mark_execution_started: Callable[[str], Awaitable[bool]]
    complete_execution: Callable[..., Awaitable[None]]
    update_job_after_run: Callable[..., Awaitable[None]]


execution_store = ScheduledJobExecutionStore(
    claim_due_jobs=_claim_due_jobs,
    mark_execution_started=_mark_execution_started,
    complete_execution=_complete_execution,
    update_job_after_run=_update_job_after_run,
)


async def _warn_catalog_drift(tenant_id: str) -> None:
    """Emit one WARN + counter when catalog job types are missing or inactive."""
    from framework.services.scheduled_job_service import (  # noqa: PLC0415  # LAYER-1: cycle via framework.services.scheduled_job_service
        find_catalog_drift,
    )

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
    metrics_client.increment(
        "worker.scheduled.catalog_drift",
        tags=[f"tenant:{tenant_id}"],
    )


async def poll_tenant(tenant_id: str, *, lane: ScheduledJobLane = ScheduledJobLane.GENERAL) -> None:
    """Reap stale executions, claim the lane's due occurrences, and run each claimed handler."""
    store = execution_store
    async with tenant_context(tenant_id):
        await _warn_catalog_drift(tenant_id)

        reaped = await reap_stale_executions(lane=lane)
        if reaped:
            logger.warning(
                f"Reaped {reaped} stale scheduled job execution(s) for tenant {tenant_id}",
                event="worker.scheduled.executions_reaped",
                data={"tenant_id": tenant_id, "reaped": reaped, "lane": lane.value},
            )

        claimed_jobs = await store.claim_due_jobs(tenant_id, lane=lane)
        if not claimed_jobs:
            return

        logger.info(f"Claimed {len(claimed_jobs)} due scheduled job occurrence(s) for tenant {tenant_id}")

        for job in claimed_jobs:
            job_id = str(job["id"])
            job_type = job["job_type"]
            exec_id = job["execution_id"]
            execution_key = job["execution_key"]
            handler = job_handlers[job_type]

            if not await store.mark_execution_started(exec_id):
                continue

            raw_config = job["config_json"]
            if raw_config is None:
                config = {}
            elif isinstance(raw_config, dict):
                config = raw_config
            else:
                await store.complete_execution(
                    exec_id,
                    "failed",
                    error=f"Scheduled job config_json must be an object, got {type(raw_config).__name__}",
                )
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
                # A result that cannot be stored as JSON fails the execution.
                _jsonb_param(handler_result)
                result = handler_result
            except asyncio.TimeoutError:
                error_msg = f"Handler timed out after {HANDLER_TIMEOUT_SECONDS}s"
                result = {
                    "failure_type": "handler_timeout",
                    "timeout_seconds": HANDLER_TIMEOUT_SECONDS,
                }
                logger.error(
                    f"Scheduled job {job_type} timed out (tenant {tenant_id}, key {execution_key})",
                    event="worker.scheduled.handler_timeout",
                    data={"tenant_id": tenant_id, "job_type": job_type, "execution_key": execution_key},
                )
            except Exception as e:  # noqa: BLE001 - recorded as the occurrence's failed execution.
                error_msg = str(e)
                result = None
                logger.error(
                    "Scheduled job handler failed",
                    event="worker.scheduled.handler_failed",
                    data={
                        "tenant_id": tenant_id,
                        "job_type": job_type,
                        "execution_key": execution_key,
                        **exception_log_data(e),
                    },
                    exc_info=True,
                )

            duration_ms = (time.monotonic_ns() // 1_000_000) - start_ms
            status = "completed" if error_msg is None else "failed"

            await store.complete_execution(exec_id, status, error=error_msg, result_json=result)
            await store.update_job_after_run(job_id, duration_ms, error=error_msg)

            tags = [f"tenant:{tenant_id}", f"job_type:{job_type}", f"status:{status}"]
            metrics_client.increment("worker.scheduled.jobs_executed", tags=tags)
            metrics_client.histogram("worker.scheduled.job_duration_ms", duration_ms, tags=tags)
