"""Internal M2M inspection/repair surface for per-tenant scheduled jobs."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Path, Query
from pydantic import BaseModel, Field

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import authorize, machine_scope
from agentflow_core.app.endpoints.principal_guards import (
    MACHINE_SCHEDULED_JOBS_SCOPE,
    require_scoped_machine_principal,
)
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.workers.scheduled_job_service import (
    DEFAULT_EXECUTION_LIMIT,
    MAX_EXECUTION_LIMIT,
    ScheduledJobExecution,
    ScheduledJobState,
    UnknownScheduledJobTypeError,
    activate_scheduled_job,
    list_scheduled_jobs,
)

router = APIRouter(prefix="/internal/scheduled-jobs", tags=["internal-scheduled-jobs"])
logger = get_logger()


class ScheduledJobExecutionResponse(BaseModel):
    id: str
    execution_key: str
    status: str
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: str | None = None


class ScheduledJobStateResponse(BaseModel):
    id: str
    job_type: str
    schedule: str
    timezone: str
    active: bool
    next_run_at: datetime | None = None
    last_run_at: datetime | None = None
    last_error: str | None = None
    last_duration_ms: int | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class ScheduledJobResponse(ScheduledJobStateResponse):
    executions: list[ScheduledJobExecutionResponse] = Field(default_factory=list)


class ScheduledJobListResponse(BaseModel):
    jobs: list[ScheduledJobResponse]


def _execution_response(row: ScheduledJobExecution) -> ScheduledJobExecutionResponse:
    return ScheduledJobExecutionResponse(
        id=str(row["id"]),
        execution_key=row["execution_key"],
        status=row["status"],
        started_at=row.get("started_at"),
        completed_at=row.get("completed_at"),
        error=redact_text(row["error"]) if isinstance(row["error"], str) else None,
    )


def _job_fields(row: ScheduledJobState) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "job_type": row["job_type"],
        "schedule": row["schedule"],
        "timezone": row["timezone"],
        "active": bool(row["active"]),
        "next_run_at": row.get("next_run_at"),
        "last_run_at": row.get("last_run_at"),
        "last_error": redact_text(row["last_error"]) if isinstance(row["last_error"], str) else None,
        "last_duration_ms": row.get("last_duration_ms"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


@router.get("", response_model=ScheduledJobListResponse)
async def list_scheduled_jobs_internal(
    execution_limit: int = Query(
        DEFAULT_EXECUTION_LIMIT,
        ge=1,
        le=MAX_EXECUTION_LIMIT,
        description="Max recent execution rows to return per job.",
    ),
    current_principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> ScheduledJobListResponse:
    """List scheduled job state for the authenticated tenant, including recent executions."""
    require_scoped_machine_principal(
        current_principal,
        required_scope=MACHINE_SCHEDULED_JOBS_SCOPE,
        detail="Scheduled jobs endpoint requires a machine principal.",
    )

    try:
        jobs = await list_scheduled_jobs(execution_limit=execution_limit)
    except ValueError as exc:
        raise ApiError(422, ErrorCode.SCHEDULE_FILTER_INVALID, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 — map unexpected DB faults to a clean 500
        logger.error(
            "Failed to list scheduled jobs",
            event="scheduled_jobs.list_failed",
            data={"tenant": current_principal.tenant_name},
            exc_info=True,
        )
        raise ApiError(500, ErrorCode.SCHEDULE_LIST_FAILED, "Failed to list scheduled jobs.") from exc

    return ScheduledJobListResponse(
        jobs=[
            ScheduledJobResponse(
                **_job_fields(job),
                executions=[_execution_response(item) for item in job.get("executions", [])],
            )
            for job in jobs
        ]
    )


@router.post("/{job_type}/activate", response_model=ScheduledJobStateResponse)
async def activate_scheduled_job_internal(
    job_type: str = Path(..., min_length=1, max_length=255),
    current_principal: AuthenticatedPrincipal = authorize(
        machine_scope(MACHINE_SCHEDULED_JOBS_SCOPE), principal=Depends(get_current_principal)
    ),
) -> ScheduledJobStateResponse:
    """Upsert a catalog scheduled job to active with the next catalog occurrence."""

    try:
        job = await activate_scheduled_job(job_type)
    except UnknownScheduledJobTypeError as exc:
        raise ApiError(404, ErrorCode.SCHEDULE_NOT_FOUND, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 — map unexpected DB faults to a clean 500
        logger.error(
            "Failed to activate scheduled job",
            event="scheduled_jobs.activate_failed",
            data={"tenant": current_principal.tenant_name, "job_type": job_type},
            exc_info=True,
        )
        raise ApiError(500, ErrorCode.SCHEDULE_ACTIVATION_FAILED, "Failed to activate scheduled job.") from exc

    logger.info(
        f"Activated scheduled job {job_type} for tenant {current_principal.tenant_name}",
        event="scheduled_jobs.activated",
        data={
            "tenant": current_principal.tenant_name,
            "job_type": job_type,
            "next_run_at": job.get("next_run_at"),
        },
    )
    return ScheduledJobStateResponse(**_job_fields(job))
