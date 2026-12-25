"""Tenant-admin operational endpoints."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field, StrictStr

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import TENANT_ADMIN, authorize
from agentflow_core.app.endpoints.conversation_cursor import keyset_page, scoped_keyset_cursor
from agentflow_core.app.endpoints.conversation_views import ConversationRunListResponse, conversation_run_to_response
from agentflow_core.app.endpoints.legacy_offset import DEPRECATED_OFFSET, legacy_offset
from agentflow_core.app.endpoints.principal_guards import require_tenant_admin_principal
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.batch.job_store import get_batch_queue_depth
from agentflow_core.batch.provider_batch_recovery import (
    ProviderBatchRecoveryConflictError,
    ProviderBatchRecoveryNotFoundError,
    ProviderBatchRecoveryVerificationError,
    attach_provider_batch_submission,
    list_ambiguous_provider_batch_submissions,
)
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.admin_audit_store import count_audit_events, list_audit_events
from agentflow_core.database.base import ConversationRunStatus
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.listing_cursor import (
    decode_keyset_cursor,
    decode_timestamp_cursor,
    encode_keyset_cursor,
    encode_timestamp_cursor,
    listing_context,
)
from agentflow_core.models.legacy_paging import DeprecatedOffset
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.outbox_service import get_outbox_queue_depth
from agentflow_core.security.redaction import redact_text

logger = get_logger()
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
    offset: DeprecatedOffset = 0
    limit: int
    next_cursor: str | None = None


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
    offset: DeprecatedOffset = 0
    limit: int
    next_cursor: str | None = None


_RECOVERY_ORDER = "created_at:asc,id:asc"


def _invalid_cursor() -> ApiError:
    return ApiError(400, ErrorCode.INVALID_LISTING_CURSOR, "Invalid or mismatched cursor.")


class AttachProviderBatchRequest(BaseModel):
    provider_batch_id: StrictStr = Field(min_length=1)
    evidence_reference: StrictStr = Field(min_length=1, max_length=1000)


class AttachProviderBatchResponse(BaseModel):
    job_id: str
    status: str


@router.get("/runs", response_model=ConversationRunListResponse)
async def list_admin_runs(
    request: Request,
    status: ConversationRunStatus | None = Query("failed"),
    since: datetime | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0, deprecated=True, description=DEPRECATED_OFFSET),
    cursor: str | None = Query(None, min_length=1, max_length=4096, description="next_cursor of the previous page"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> ConversationRunListResponse:
    """Runs across the tenant, most recently updated first."""
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for run diagnostics.")
    skip = legacy_offset(offset, cursor)
    scope = f"admin-runs:{status}:{since.isoformat() if since else None}"
    context, after = scoped_keyset_cursor(request, current_user, scope=scope, cursor=cursor)
    try:
        runs, total = await asyncio.gather(
            ConversationService.list_all_runs(
                status=status, since=since, limit=limit + 1, after=after, legacy_offset=skip
            ),
            ConversationService.count_all_runs(status=status, since=since),
        )
    except ValueError as exc:
        raise ApiError(400, ErrorCode.ADMIN_RUN_FILTER_INVALID, str(exc)) from exc
    runs, next_cursor = keyset_page(runs, limit, context=context)
    return ConversationRunListResponse(
        runs=[conversation_run_to_response(run) for run in runs],
        total=total,
        limit=limit,
        offset=skip,
        next_cursor=next_cursor,
    )


@router.get("/queues", response_model=QueueDepthSnapshotResponse)
async def get_queue_depths(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> QueueDepthSnapshotResponse:
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for queue diagnostics.")
    outbox, batch_jobs = await asyncio.gather(
        get_outbox_queue_depth(),
        get_batch_queue_depth(),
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
    offset: int = Query(0, ge=0, deprecated=True, description=DEPRECATED_OFFSET),
    cursor: str | None = Query(None, min_length=1, max_length=2048),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> AdminAuditEventListResponse:
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for audit events.")
    skip = legacy_offset(offset, cursor)
    context = listing_context(
        listing="admin_audit_events",
        tenant=current_user.tenant_name,
        caller=current_user.user_id,
        resource_type=resource_type,
        action=action,
        since=since.isoformat() if since is not None else None,
    )
    after = None
    if cursor is not None:
        try:
            created_at, event_id = decode_timestamp_cursor(cursor, context=context, field="created_at")
        except ValueError as exc:
            raise _invalid_cursor() from exc
        after = (created_at.replace(tzinfo=timezone.utc), event_id)
    events, total = await asyncio.gather(
        list_audit_events(
            resource_type=resource_type, action=action, since=since, limit=limit + 1, after=after, legacy_offset=skip
        ),
        count_audit_events(resource_type=resource_type, action=action, since=since),
    )
    page = events[:limit]
    next_cursor = (
        encode_timestamp_cursor(page[-1].created_at, page[-1].id, context=context, field="created_at")
        if len(events) > limit
        else None
    )
    return AdminAuditEventListResponse(
        events=[AdminAuditEventResponse(**event.__dict__) for event in page],
        total=total,
        limit=limit,
        offset=skip,
        next_cursor=next_cursor,
    )


@router.get(
    "/provider-batch-recoveries",
    response_model=ProviderBatchRecoveryListResponse,
)
async def list_admin_provider_batch_recoveries(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0, deprecated=True, description=DEPRECATED_OFFSET),
    cursor: str | None = Query(None, min_length=1, max_length=2048),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> ProviderBatchRecoveryListResponse:
    skip = legacy_offset(offset, cursor)
    await require_tenant_admin_principal(
        current_user,
        detail="Tenant admin permission required for provider-batch recovery.",
    )
    context = listing_context(
        listing="provider_batch_recoveries", tenant=current_user.tenant_name, caller=current_user.user_id
    )
    after = None
    if cursor is not None:
        try:
            position = decode_keyset_cursor(cursor, context=context, order=_RECOVERY_ORDER, fields=("created_at", "id"))
            created_at = datetime.fromisoformat(position["created_at"])
            if created_at.tzinfo is None:
                raise ValueError("cursor timestamp must carry its offset")
        except ValueError as exc:
            raise _invalid_cursor() from exc
        after = (created_at, position["id"])
    items, total = await list_ambiguous_provider_batch_submissions(
        limit=limit + 1,
        after=after,
        legacy_offset=skip,
    )
    page = items[:limit]
    next_cursor = (
        encode_keyset_cursor(
            {"created_at": page[-1]["created_at"].isoformat(), "id": page[-1]["job_id"]},
            context=context,
            order=_RECOVERY_ORDER,
        )
        if len(items) > limit
        else None
    )
    return ProviderBatchRecoveryListResponse(
        recoveries=[ProviderBatchRecoveryResponse(**item) for item in page],
        total=total,
        limit=limit,
        offset=skip,
        next_cursor=next_cursor,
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
        raise ApiError(404, ErrorCode.BATCH_RECOVERY_NOT_FOUND, "Provider-batch recovery was not found.") from exc
    except ProviderBatchRecoveryConflictError as exc:
        raise ApiError(409, ErrorCode.BATCH_RECOVERY_CONFLICT, redact_text(str(exc))) from exc
    except ProviderBatchRecoveryVerificationError as exc:
        logger.warning(
            "Provider batch could not be verified for recovery attach",
            event="admin.provider_batch_recovery.verification_failed",
            data={"job_id": job_id, "error_type": type(exc).__name__, "error": redact_text(str(exc), max_chars=500)},
        )
        raise ApiError(
            502,
            ErrorCode.BATCH_LOOKUP_FAILED,
            "The provider batch could not be retrieved with the tenant's credential, so it was not attached.",
            {"error": redact_text(str(exc), max_chars=500)},
        ) from exc
    except ValueError as exc:
        raise ApiError(400, ErrorCode.BATCH_RECOVERY_INVALID, redact_text(str(exc))) from exc
    return AttachProviderBatchResponse(**result)
