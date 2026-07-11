"""Tenant-admin operational endpoints."""

from __future__ import annotations

import asyncio
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from app.endpoints.conversations import (
    ConversationRunListResponse,
    ScheduledWakeupResponse,
    _conversation_run_to_response,
    _scheduled_wakeup_to_response,
)
from app.endpoints.principal_guards import require_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.batch.job_store import get_batch_queue_depth
from framework.database.base import ConversationRunStatus
from framework.scheduling.store import (
    SCHEDULED_WAKEUP_STATUS_SCHEDULED,
    count_scheduled_wakeups,
    get_scheduled_wakeup_queue_depth,
    list_scheduled_wakeups,
)
from framework.services.admin_audit_log_service import count_audit_events, list_audit_events
from framework.services.conversation_service import ConversationService
from framework.services.outbox_service import get_outbox_queue_depth

router = APIRouter(prefix="/admin", tags=["admin"])


class QueueDepthResponse(BaseModel):
    pending: int
    oldest_pending_at: datetime | None = None


class QueueDepthSnapshotResponse(BaseModel):
    outbox: QueueDepthResponse
    batch_jobs: QueueDepthResponse
    scheduled_wakeups: QueueDepthResponse


class ScheduledWakeupListResponse(BaseModel):
    wakeups: list[ScheduledWakeupResponse]
    total: int
    limit: int
    offset: int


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
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ConversationRunListResponse(
        runs=[_conversation_run_to_response(run) for run in runs],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/queues", response_model=QueueDepthSnapshotResponse)
async def get_queue_depths(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> QueueDepthSnapshotResponse:
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for queue diagnostics.")
    outbox, batch_jobs, scheduled_wakeups = await asyncio.gather(
        get_outbox_queue_depth(),
        get_batch_queue_depth(tenant_id=current_user.tenant_name),
        get_scheduled_wakeup_queue_depth(lease_seconds=900),
    )
    return QueueDepthSnapshotResponse(
        outbox=QueueDepthResponse(**outbox),
        batch_jobs=QueueDepthResponse(**batch_jobs),
        scheduled_wakeups=QueueDepthResponse(**scheduled_wakeups),
    )


@router.get("/scheduled-wakeups", response_model=ScheduledWakeupListResponse)
async def list_admin_scheduled_wakeups(
    status: str | None = Query(SCHEDULED_WAKEUP_STATUS_SCHEDULED),
    due_before: datetime | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> ScheduledWakeupListResponse:
    await require_tenant_admin_principal(
        current_user,
        detail="Tenant admin permission required for scheduled wake-up diagnostics.",
    )
    try:
        wakeups, total = await asyncio.gather(
            list_scheduled_wakeups(status=status, due_before=due_before, limit=limit, offset=offset),
            count_scheduled_wakeups(status=status, due_before=due_before),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ScheduledWakeupListResponse(
        wakeups=[_scheduled_wakeup_to_response(record) for record in wakeups],
        total=total,
        limit=limit,
        offset=offset,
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
