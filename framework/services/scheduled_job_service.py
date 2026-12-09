"""Read/repair helpers for per-tenant ``scheduled_jobs`` catalog rows."""

from __future__ import annotations

from datetime import datetime
from typing import TypedDict

from sqlalchemy import text

from framework.database.connection import get_async_session, require_current_tenant
from framework.utils.scheduled_job_time import calculate_next_run
from framework.workers.scheduled_job_handlers import get_scheduled_job_specs

DEFAULT_EXECUTION_LIMIT = 10
MAX_EXECUTION_LIMIT = 50


class UnknownScheduledJobTypeError(ValueError):
    """Raised when ``job_type`` is not in the code catalog."""


class ScheduledJobExecution(TypedDict):
    id: str
    execution_key: str
    status: str
    started_at: datetime | None
    completed_at: datetime | None
    error: str | None


class ScheduledJobState(TypedDict):
    """A ``scheduled_jobs`` row for the current tenant."""

    id: str
    job_type: str
    schedule: str
    timezone: str
    active: bool
    next_run_at: datetime | None
    last_run_at: datetime | None
    last_error: str | None
    last_duration_ms: int | None
    created_at: datetime | None
    updated_at: datetime | None


class ScheduledJob(ScheduledJobState):
    """A scheduled job row with its most recent executions, newest first."""

    executions: list[ScheduledJobExecution]


def catalog_job_types(tenant_id: str) -> tuple[str, ...]:
    return tuple(spec["job_type"] for spec in get_scheduled_job_specs(tenant_id))


def _require_tenant() -> str:
    return require_current_tenant("Cannot inspect scheduled jobs without a current tenant")


async def list_scheduled_jobs(*, execution_limit: int = DEFAULT_EXECUTION_LIMIT) -> list[ScheduledJob]:
    """Return every scheduled job row for the current tenant plus recent executions."""
    if execution_limit < 1 or execution_limit > MAX_EXECUTION_LIMIT:
        raise ValueError(f"execution_limit must be between 1 and {MAX_EXECUTION_LIMIT}")

    tenant_id = _require_tenant()
    async with get_async_session() as session:
        jobs_result = await session.execute(
            text(
                """
                SELECT id, job_type, schedule, timezone, active, next_run_at, last_run_at, last_error,
                       last_duration_ms, created_at, updated_at
                FROM scheduled_jobs
                WHERE tenant_id = :tenant_id
                ORDER BY job_type ASC
                """
            ),
            {"tenant_id": tenant_id},
        )
        jobs = [dict(row) for row in jobs_result.mappings().all()]
        if not jobs:
            return []

        job_ids = [str(job["id"]) for job in jobs]
        executions_result = await session.execute(
            text(
                """
                SELECT id, job_id, execution_key, status, started_at, completed_at, error
                FROM (
                    SELECT id, job_id, execution_key, status, started_at, completed_at, error,
                           ROW_NUMBER() OVER (
                               PARTITION BY job_id
                               ORDER BY COALESCE(started_at, completed_at) DESC NULLS LAST, id DESC
                           ) AS rn
                    FROM scheduled_job_executions
                    WHERE tenant_id = :tenant_id
                      AND job_id = ANY(CAST(:job_ids AS uuid[]))
                ) ranked
                WHERE rn <= :execution_limit
                ORDER BY job_id ASC, rn ASC
                """
            ),
            {"tenant_id": tenant_id, "job_ids": job_ids, "execution_limit": execution_limit},
        )
        executions_by_job: dict[str, list[ScheduledJobExecution]] = {job_id: [] for job_id in job_ids}
        for row in executions_result.mappings().all():
            executions_by_job[str(row["job_id"])].append(
                {
                    "id": str(row["id"]),
                    "execution_key": row["execution_key"],
                    "status": row["status"],
                    "started_at": row["started_at"],
                    "completed_at": row["completed_at"],
                    "error": row["error"],
                }
            )

    return [
        {
            "id": str(job["id"]),
            "job_type": job["job_type"],
            "schedule": job["schedule"],
            "timezone": job["timezone"],
            "active": bool(job["active"]),
            "next_run_at": job["next_run_at"],
            "last_run_at": job["last_run_at"],
            "last_error": job["last_error"],
            "last_duration_ms": job["last_duration_ms"],
            "created_at": job["created_at"],
            "updated_at": job["updated_at"],
            "executions": executions_by_job[str(job["id"])],
        }
        for job in jobs
    ]


async def activate_scheduled_job(job_type: str) -> ScheduledJobState:
    """Upsert a catalog job to active with the next catalog occurrence.

    Idempotent: re-running with the same catalog defaults keeps the row active and
    refreshes ``schedule`` / ``timezone`` / ``next_run_at`` from the code catalog.
    """
    tenant_id = _require_tenant()
    catalog = {spec["job_type"]: spec for spec in get_scheduled_job_specs(tenant_id)}
    spec = catalog.get(job_type)
    if spec is None:
        raise UnknownScheduledJobTypeError(f"Unknown scheduled job type: {job_type}")

    next_run_at = calculate_next_run(spec["schedule"], spec["timezone"])

    async with get_async_session() as session:
        result = await session.execute(
            text(
                """
                INSERT INTO scheduled_jobs
                    (id, tenant_id, job_type, schedule, timezone, active, next_run_at,
                     last_error, created_at, updated_at)
                VALUES
                    (gen_random_uuid(), :tenant_id, :job_type, :schedule, :timezone, true, :next_run_at,
                     NULL, now(), now())
                ON CONFLICT (tenant_id, job_type) DO UPDATE SET
                    schedule = EXCLUDED.schedule,
                    timezone = EXCLUDED.timezone,
                    active = true,
                    next_run_at = EXCLUDED.next_run_at,
                    last_error = NULL,
                    updated_at = now()
                RETURNING id, job_type, schedule, timezone, active, next_run_at, last_run_at,
                          last_error, last_duration_ms, created_at, updated_at
                """
            ),
            {
                "tenant_id": tenant_id,
                "job_type": job_type,
                "schedule": spec["schedule"],
                "timezone": spec["timezone"],
                "next_run_at": next_run_at,
            },
        )
        row = result.mappings().one()
        await session.commit()

    return {
        "id": str(row["id"]),
        "job_type": row["job_type"],
        "schedule": row["schedule"],
        "timezone": row["timezone"],
        "active": bool(row["active"]),
        "next_run_at": row["next_run_at"],
        "last_run_at": row["last_run_at"],
        "last_error": row["last_error"],
        "last_duration_ms": row["last_duration_ms"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


async def find_catalog_drift(tenant_id: str) -> list[dict[str, str]]:
    """Return catalog job types that are missing or inactive for ``tenant_id``.

    Cheap poll-cycle check: one SELECT of ``job_type, active`` vs the in-code catalog.
    """
    expected = catalog_job_types(tenant_id)
    async with get_async_session() as session:
        result = await session.execute(
            text(
                """
                SELECT job_type, active
                FROM scheduled_jobs
                WHERE tenant_id = :tenant_id
                  AND job_type = ANY(CAST(:job_types AS text[]))
                """
            ),
            {"tenant_id": tenant_id, "job_types": list(expected)},
        )
        present = {str(row["job_type"]): bool(row["active"]) for row in result.mappings().all()}

    drift: list[dict[str, str]] = []
    for job_type in expected:
        if job_type not in present:
            drift.append({"job_type": job_type, "reason": "missing"})
        elif not present[job_type]:
            drift.append({"job_type": job_type, "reason": "inactive"})
    return drift
