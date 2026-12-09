"""Tenant-admin operational endpoints."""

from __future__ import annotations

import asyncio
from datetime import datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field, StrictStr

from app.api_errors import ApiError
from app.authorization import TENANT_ADMIN, authorize
from app.endpoints.conversations import ConversationRunListResponse, conversation_run_to_response
from app.endpoints.principal_guards import require_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.batch.job_store import get_batch_queue_depth
from framework.batch.provider_batch_recovery import (
    ProviderBatchRecoveryConflictError,
    ProviderBatchRecoveryNotFoundError,
    ProviderBatchRecoveryVerificationError,
    attach_provider_batch_submission,
    list_ambiguous_provider_batch_submissions,
)
from framework.database.base import ConversationRunStatus
from framework.error_codes import ErrorCode
from framework.security.redaction import redact_text
from framework.services.admin_audit_log_service import count_audit_events, list_audit_events
from framework.services.conversation_service import ConversationService
from framework.services.outbox_service import get_outbox_queue_depth

router = APIRouter(prefix="/admin", tags=["admin"])


class QueueDepthResponse(BaseModel):
    pending: int
    oldest_pending_at: datetime | None = None
    terminal: int = 0


class QueueDepthSnapshotResponse(BaseModel):
    outbox: QueueDepthResponse
    batch_jobs: QueueDepthResponse


class AdminAuditEventResponse(BaseModel):
    id: str
    created_at: datetime
    tenant_name: str
    actor_user_id: str
    actor_principal_type: str
    action: str
    resource_type: str
    resource_id: str
    before: dict | None = None
    after: dict | None = None


class AdminAuditEventListResponse(BaseModel):
    events: list[AdminAuditEventResponse]
    total: int
    limit: int
    offset: int


class ProviderBatchRecoveryResponse(BaseModel):
    job_id: str
    created_at: datetime
    submission_started_at: datetime
    provider: str
    model: str
    correlation_id: str
    total_items: int


class ProviderBatchRecoveryListResponse(BaseModel):
    recoveries: list[ProviderBatchRecoveryResponse]
    total: int
    limit: int
    offset: int


class AttachProviderBatchRequest(BaseModel):
    provider_batch_id: StrictStr = Field(min_length=1)
    evidence_reference: StrictStr = Field(min_length=1, max_length=1000)


class AttachProviderBatchResponse(BaseModel):
    job_id: str
    status: str


@router.get("/runs", response_model=ConversationRunListResponse)
async def list_admin_runs(
    status: ConversationRunStatus | None = Query("failed"),
    since: datetime | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> ConversationRunListResponse:
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for run diagnostics.")
    try:
        runs, total = await asyncio.gather(
            ConversationService.list_all_runs(status=status, since=since, limit=limit, offset=offset),
            ConversationService.count_all_runs(status=status, since=since),
        )
    except ValueError as exc:
        raise ApiError(400, ErrorCode.BAD_REQUEST, str(exc)) from exc
    return ConversationRunListResponse(
        runs=[conversation_run_to_response(run) for run in runs],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/queues", response_model=QueueDepthSnapshotResponse)
async def get_queue_depths(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> QueueDepthSnapshotResponse:
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for queue diagnostics.")
    outbox, batch_jobs = await asyncio.gather(
        get_outbox_queue_depth(),
        get_batch_queue_depth(tenant_id=current_user.tenant_name),
    )
    return QueueDepthSnapshotResponse(
        outbox=QueueDepthResponse.model_validate(outbox),
        batch_jobs=QueueDepthResponse(**batch_jobs),
    )


@router.get("/audit-events", response_model=AdminAuditEventListResponse)
async def list_admin_audit_events(
    resource_type: str | None = Query(None),
    action: str | None = Query(None),
    since: datetime | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> AdminAuditEventListResponse:
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for audit events.")
    events, total = await asyncio.gather(
        list_audit_events(resource_type=resource_type, action=action, since=since, limit=limit, offset=offset),
        count_audit_events(resource_type=resource_type, action=action, since=since),
    )
    return AdminAuditEventListResponse(
        events=[AdminAuditEventResponse(**event.__dict__) for event in events],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/provider-batch-recoveries",
    response_model=ProviderBatchRecoveryListResponse,
)
async def list_admin_provider_batch_recoveries(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> ProviderBatchRecoveryListResponse:
    await require_tenant_admin_principal(
        current_user,
        detail="Tenant admin permission required for provider-batch recovery.",
    )
    items, total = await list_ambiguous_provider_batch_submissions(
        tenant_id=current_user.tenant_name,
        limit=limit,
        offset=offset,
    )
    return ProviderBatchRecoveryListResponse(
        recoveries=[ProviderBatchRecoveryResponse(**item) for item in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/provider-batch-recoveries/{job_id}/attach",
    response_model=AttachProviderBatchResponse,
)
async def attach_admin_provider_batch_recovery(
    job_id: str,
    request: AttachProviderBatchRequest,
    current_user: AuthenticatedPrincipal = authorize(
        TENANT_ADMIN, detail="Tenant admin permission required for provider-batch recovery."
    ),
) -> AttachProviderBatchResponse:
    try:
        result = await attach_provider_batch_submission(
            tenant_id=current_user.tenant_name,
            job_id=job_id,
            provider_batch_id=request.provider_batch_id,
            evidence_reference=request.evidence_reference,
            actor_user_id=current_user.user_id,
            actor_principal_kind=current_user.principal_kind,
        )
    except ProviderBatchRecoveryNotFoundError as exc:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Provider-batch recovery was not found.") from exc
    except ProviderBatchRecoveryConflictError as exc:
        raise ApiError(409, ErrorCode.CONFLICT, redact_text(str(exc))) from exc
    except ProviderBatchRecoveryVerificationError as exc:
        raise ApiError(502, ErrorCode.SERVER_ERROR, redact_text(str(exc))) from exc
    except ValueError as exc:
        raise ApiError(400, ErrorCode.BAD_REQUEST, redact_text(str(exc))) from exc
    return AttachProviderBatchResponse(**result)
