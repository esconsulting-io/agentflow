"""
Enhanced Approval API Endpoints

FastAPI endpoints for managing user approval workflows in tool execution.
Provides comprehensive approval management with better error handling.
"""

from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, Path, Query, Response, Security
from pydantic import BaseModel, Field, field_validator

from agentflow_core.app.api_errors import ApiError, legacy_detail_message
from agentflow_core.app.authorization import CALLER_OWNED, READ_ONLY, TENANT_ADMIN, authorize
from agentflow_core.app.endpoints.legacy_offset import DEPRECATED_OFFSET, legacy_offset
from agentflow_core.app.endpoints.principal_guards import MACHINE_AGENT_CHAT_SCOPE, require_tenant_admin_principal
from agentflow_core.app.middleware.auth import get_current_principal, get_current_user
from agentflow_core.approvals.approval_statistics import ApprovalStatisticsUnavailable
from agentflow_core.approvals.tool_pre_authorization import approval_contract
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.database.base import PendingApprovalPosition
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.listing_cursor import decode_keyset_cursor, encode_keyset_cursor, listing_context
from agentflow_core.models.approval_models import (
    ApprovalArgumentsLockedError,
    ApprovalDecisionOutcome,
    ApprovalInvalidStatusError,
    ApprovalNotFoundError,
    ApprovalOrphanedError,
    ApprovalPermissionError,
    ApprovalRequest,
    ApprovalStatus,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.tools.approval_manager import get_approval_manager
from agentflow_core.tools.registry import tool_registry

logger = get_logger()

# Router with authentication required for all routes
router = APIRouter(
    prefix="/approvals",
    tags=["approvals"],
)


# === Request/Response Models ===


class ApprovalResponseRequest(BaseModel):
    """Request model for responding to an approval."""

    status: Literal[ApprovalStatus.APPROVED, ApprovalStatus.DENIED] = Field(..., description="Approval decision")
    reason: str | None = Field(None, description="Reason for the decision")
    modified_arguments: dict[str, Any] | None = Field(
        None,
        description="Optional approved replacement arguments for this tool call",
    )


class BulkApprovalRequest(BaseModel):
    """Request model for bulk approval operations."""

    approval_ids: list[str] = Field(min_length=1, max_length=100, description="Distinct approval request IDs")
    status: Literal[ApprovalStatus.APPROVED, ApprovalStatus.DENIED] = Field(..., description="Status to apply to all")
    reason: str | None = Field(None, description="Reason for bulk action")

    @field_validator("approval_ids")
    @classmethod
    def require_distinct_ids(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("approval_ids must be distinct")
        return values


class ApprovalMutationReceipt(BaseModel):
    approval_id: str
    success: Literal[True]
    message: str
    delivery: Literal[ApprovalDecisionOutcome.ACCEPTED, ApprovalDecisionOutcome.APPLIED]


class ApprovalDecisionReceipt(ApprovalMutationReceipt):
    status: Literal[ApprovalStatus.APPROVED, ApprovalStatus.DENIED]
    approver: str


class ApprovalCancellationReceipt(ApprovalMutationReceipt):
    reason: str
    cancelled_by: str


class BulkApprovalResult(BaseModel):
    approval_id: str
    success: bool
    delivery: ApprovalDecisionOutcome | None = None
    status: Literal[ApprovalStatus.APPROVED, ApprovalStatus.DENIED] | None = None
    error: str | None = None


class BulkApprovalReceipt(BaseModel):
    results: list[BulkApprovalResult]
    total_processed: int
    successful: int
    failed: int
    bulk_status: Literal[ApprovalStatus.APPROVED, ApprovalStatus.DENIED]
    processed_by: str


class ApprovalListResponse(BaseModel):
    """Response model for listing approvals."""

    approvals: list[ApprovalRequest]
    total: int
    pending: int
    expired: int
    page: int
    page_size: int
    has_more: bool = False
    next_cursor: str | None = Field(default=None, description="Continue the listing; null on the last page.")


class ApprovalStatsResponse(BaseModel):
    """Response model for approval statistics."""

    tool_id: str
    tool_name: str
    total_requests: int
    approved_count: int
    denied_count: int
    timeout_count: int
    cancelled_count: int
    orphaned_count: int
    success_rate: float
    avg_response_time: float


class DashboardSummaryResponse(BaseModel):
    """Response model for approval dashboard summary."""

    total_pending: int
    expiring_soon: int
    total_today: int
    approval_rate: float
    avg_response_time: float


# === API Endpoints ===


_PENDING_APPROVAL_ORDER = "escalated:desc,timestamp:desc,id:desc"
_PENDING_APPROVAL_FIELDS = ("escalated", "timestamp", "id")


def _pending_approval_context(
    current_user: AuthenticatedPrincipal, *, tool_name: str | None, include_expired: bool
) -> str:
    return listing_context(
        listing="pending_approvals",
        tenant=current_user.tenant_name,
        caller=current_user.user_id,
        tool_name=None if tool_name is None else tool_name.lower(),
        include_expired=include_expired,
    )


def _decode_pending_approval_cursor(cursor: str, *, context: str) -> PendingApprovalPosition:
    try:
        position = decode_keyset_cursor(
            cursor, context=context, order=_PENDING_APPROVAL_ORDER, fields=_PENDING_APPROVAL_FIELDS
        )
        if position["escalated"] not in {"true", "false"}:
            raise ValueError
        timestamp = datetime.fromisoformat(position["timestamp"])
        if timestamp.tzinfo is None:
            raise ValueError
    except ValueError as exc:
        raise ApiError(400, ErrorCode.INVALID_LISTING_CURSOR, "Invalid or mismatched approval cursor.") from exc
    return PendingApprovalPosition(
        escalated=position["escalated"] == "true", timestamp=timestamp.astimezone(timezone.utc), id=position["id"]
    )


def _encode_pending_approval_cursor(request: ApprovalRequest, *, context: str) -> str:
    return encode_keyset_cursor(
        {
            "escalated": "true" if request.escalated else "false",
            "timestamp": request.timestamp.astimezone(timezone.utc).isoformat(),
            "id": request.id,
        },
        context=context,
        order=_PENDING_APPROVAL_ORDER,
    )


@router.get("/pending", response_model=ApprovalListResponse)
async def get_pending_approvals(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    page: int = Query(1, ge=1, deprecated=True, description=DEPRECATED_OFFSET),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    tool_name: str | None = Query(None, min_length=1, max_length=255, description="Filter by tool name"),
    include_expired: bool = Query(False, description="Include expired requests"),
    cursor: str | None = Query(None, min_length=1, max_length=2048, description="next_cursor of the previous page"),
):
    """The current user's pending approval requests, escalated then newest first, one keyset page at a time."""
    skip = legacy_offset((page - 1) * page_size, cursor)
    context = _pending_approval_context(current_user, tool_name=tool_name, include_expired=include_expired)
    after = _decode_pending_approval_cursor(cursor, context=context) if cursor is not None else None
    result = await get_approval_manager().get_pending_approval_page(
        approver_id=current_user.user_id,
        tool_name=tool_name,
        include_expired=include_expired,
        limit=page_size,
        after=after,
        legacy_offset=skip,
    )
    next_cursor = (
        _encode_pending_approval_cursor(result.approvals[-1], context=context)
        if result.has_more and result.approvals
        else None
    )
    return ApprovalListResponse(
        approvals=result.approvals,
        total=result.total,
        pending=result.total - result.expired,
        expired=result.expired,
        page=page,
        page_size=page_size,
        has_more=next_cursor is not None,
        next_cursor=next_cursor,
    )


@router.get("/{approval_id}", response_model=ApprovalRequest)
async def get_approval_request(
    approval_id: str = Path(..., description="Approval request ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """
    Get a specific approval request by ID.

    Args:
        approval_id: Approval request ID
        current_user: Authenticated user from JWT token

    Returns:
        Approval request details

    Raises:
        HTTPException: If request not found or user lacks permission
    """
    approval_manager = get_approval_manager()

    # Get the approval request
    approval = await approval_manager.get_approval_request(approval_id)

    if not approval:
        raise ApiError(404, ErrorCode.APPROVAL_NOT_FOUND, "Approval request not found")

    # Check if user can view this approval
    if approval.user_id != current_user.user_id:
        raise ApiError(403, ErrorCode.APPROVAL_VIEW_DENIED, "Not authorized to view this approval")

    return approval


@router.post(
    "/{approval_id}/respond",
    response_model=ApprovalDecisionReceipt,
    responses={202: {"model": ApprovalDecisionReceipt}},
    dependencies=[authorize(CALLER_OWNED)],
)
async def respond_to_approval(
    response_data: ApprovalResponseRequest,
    response: Response,
    approval_id: str = Path(..., description="Approval request ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """
    Respond to an approval request (approve, deny, etc.).

    Args:
        approval_id: Approval request ID
        response_data: Approval response details
        current_user: Authenticated user from JWT token

    Returns:
        Success confirmation with response details

    Raises:
        HTTPException: If request not found, permission denied, or other error
    """
    approval_manager = get_approval_manager()

    # Submit the response
    try:
        outcome = await approval_manager.respond_to_approval(
            request_id=approval_id,
            status=response_data.status,
            approver_id=current_user.user_id,
            reason=response_data.reason,
            modified_arguments=response_data.modified_arguments,
        )
    except ApprovalNotFoundError:
        raise ApiError(404, ErrorCode.APPROVAL_NOT_FOUND, "Approval request not found") from None
    except ApprovalPermissionError:
        raise ApiError(403, ErrorCode.APPROVAL_RESPONSE_DENIED, "Not authorized to respond to this approval") from None
    except (ApprovalInvalidStatusError, ApprovalArgumentsLockedError) as exc:
        raise ApiError(422, ErrorCode.APPROVAL_RESPONSE_INVALID, str(exc)) from None
    except ApprovalOrphanedError:
        outcome = ApprovalDecisionOutcome.REJECTED

    if outcome == ApprovalDecisionOutcome.REJECTED:
        resolved = await ArtifactService.get_approval_response(approval_id)
        if resolved is None:
            error_detail = {
                "code": "approval_resolution_pending",
                "message": "The approval decision could not be confirmed. Try again shortly.",
            }
            raise ApiError(
                503,
                ErrorCode.APPROVAL_RESOLUTION_PENDING,
                legacy_detail_message(error_detail),
                error_detail,
                legacy_detail=error_detail,
            )
        error_detail = {
            "code": "approval_resolved",
            "message": "The approval request has already resolved.",
            "approval_status": resolved.status.value,
            "approval_wait_ms": None
            # Execution-stop bounds are available in timeline hydration, not this decision conflict.
            if resolved.status in {ApprovalStatus.CANCELLED, ApprovalStatus.ORPHANED, ApprovalStatus.TIMEOUT}
            or resolved.response_time_seconds is None
            else round(resolved.response_time_seconds * 1000),
        }
        raise ApiError(
            409,
            ErrorCode.APPROVAL_RESOLVED,
            legacy_detail_message(error_detail),
            error_detail,
            legacy_detail=error_detail,
        )

    if outcome == ApprovalDecisionOutcome.ACCEPTED:
        response.status_code = 202
    return {
        "success": True,
        "message": (
            f"Approval request {response_data.status.value} successfully"
            if outcome == ApprovalDecisionOutcome.APPLIED
            else "Approval response accepted for processing"
        ),
        "delivery": outcome.value,
        "approval_id": approval_id,
        "status": response_data.status.value,
        "approver": current_user.user_id,
    }


@router.delete(
    "/{approval_id}",
    response_model=ApprovalCancellationReceipt,
    responses={202: {"model": ApprovalCancellationReceipt}},
    dependencies=[authorize(CALLER_OWNED)],
)
async def cancel_approval(
    response: Response,
    approval_id: str = Path(..., description="Approval request ID"),
    reason: str = Query("Cancelled by user", description="Cancellation reason"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """
    Cancel a pending approval request.

    Args:
        approval_id: Approval request ID
        reason: Cancellation reason
        current_user: Authenticated user from JWT token

    Returns:
        Success confirmation
    """
    approval_manager = get_approval_manager()

    try:
        outcome = await approval_manager.cancel_approval(
            request_id=approval_id, reason=reason, canceller_id=current_user.user_id
        )
    except ApprovalPermissionError:
        raise ApiError(403, ErrorCode.APPROVAL_CANCEL_DENIED, "Not authorized to cancel this approval") from None
    except ApprovalOrphanedError as exc:
        raise ApiError(409, ErrorCode.APPROVAL_ORPHANED, str(exc)) from exc

    if outcome == ApprovalDecisionOutcome.REJECTED:
        if await approval_manager.get_approval_request(approval_id) is None:
            raise ApiError(404, ErrorCode.APPROVAL_NOT_FOUND, "Approval request not found")
        raise ApiError(409, ErrorCode.APPROVAL_RESOLVED, "Approval request is unavailable or already processed")

    if outcome == ApprovalDecisionOutcome.ACCEPTED:
        response.status_code = 202
    return {
        "success": True,
        "message": "Approval request cancelled successfully"
        if outcome == ApprovalDecisionOutcome.APPLIED
        else "Approval cancellation accepted for processing",
        "delivery": outcome.value,
        "approval_id": approval_id,
        "reason": reason,
        "cancelled_by": current_user.user_id,
    }


@router.get(
    "/tools/{tool_id}/stats",
    response_model=ApprovalStatsResponse,
    responses={503: {"description": "Durable approval statistics are temporarily unavailable"}},
)
async def get_tool_approval_stats(
    tool_id: str = Path(..., description="Tool ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """
    Get approval statistics for a specific tool.

    Args:
        tool_id: Tool ID
        current_user: Authenticated user from JWT token

    Returns:
        Tool approval statistics
    """
    approval_manager = get_approval_manager()

    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required for approval administration."
    )
    # Get tool stats
    try:
        stats = await approval_manager.get_approval_statistics(tool_id)
    except ApprovalStatisticsUnavailable as exc:
        logger.warning("Tool approval statistics unavailable", event="approval.tool_stats_unavailable", exc_info=True)
        raise ApiError(
            503,
            ErrorCode.APPROVAL_STATISTICS_UNAVAILABLE,
            "Approval statistics for this tool are temporarily unavailable. Try again shortly.",
            headers={"Retry-After": "30"},
        ) from exc

    if not stats:
        raise ApiError(404, ErrorCode.APPROVAL_STATISTICS_MISSING, "No approval statistics found for this tool")

    return ApprovalStatsResponse(
        tool_id=stats.tool_id,
        tool_name=stats.tool_name,
        total_requests=stats.total_requests,
        approved_count=stats.approved_count,
        denied_count=stats.denied_count,
        timeout_count=stats.timeout_count,
        cancelled_count=stats.cancelled_count,
        orphaned_count=stats.orphaned_count,
        success_rate=stats.success_rate,
        avg_response_time=stats.avg_response_time,
    )


@router.get(
    "/dashboard/summary",
    response_model=DashboardSummaryResponse,
    responses={503: {"description": "Durable approval statistics are temporarily unavailable"}},
)
async def get_approval_dashboard_summary(current_user: AuthenticatedPrincipal = Depends(get_current_user)):
    """
    Get summary data for approval dashboard.

    Args:
        current_user: Authenticated user from JWT token

    Returns:
        Dashboard summary data
    """
    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required for approval administration."
    )
    approval_manager = get_approval_manager()

    try:
        summary = await approval_manager.get_dashboard_statistics(current_user.user_id)
    except ApprovalStatisticsUnavailable as exc:
        logger.warning(
            "Approval dashboard statistics unavailable", event="approval.dashboard_stats_unavailable", exc_info=True
        )
        raise ApiError(
            503,
            ErrorCode.APPROVAL_SUMMARY_UNAVAILABLE,
            "The approval dashboard summary is temporarily unavailable. Try again shortly.",
            headers={"Retry-After": "30"},
        ) from exc
    return DashboardSummaryResponse(**asdict(summary))


@router.post("/bulk-respond", response_model=BulkApprovalReceipt, response_model_exclude_unset=True)
async def bulk_respond_to_approvals(
    bulk_request: BulkApprovalRequest,
    current_user: AuthenticatedPrincipal = authorize(
        TENANT_ADMIN, detail="Tenant admin permission required for approval administration."
    ),
):
    """
    Respond to multiple approval requests in bulk.

    Args:
        bulk_request: Bulk approval request data
        current_user: Authenticated user from JWT token

    Returns:
        Bulk response results
    """
    approval_manager = get_approval_manager()
    results = []

    for approval_id in bulk_request.approval_ids:
        try:
            outcome = await approval_manager.respond_to_approval(
                request_id=approval_id,
                status=bulk_request.status,
                approver_id=current_user.user_id,
                reason=bulk_request.reason,
            )

            result = {
                "approval_id": approval_id,
                "success": outcome != ApprovalDecisionOutcome.REJECTED,
                "delivery": outcome.value,
                "status": bulk_request.status.value,
            }
            if outcome == ApprovalDecisionOutcome.REJECTED:
                result["error"] = "Approval request is expired, unavailable, or already processed"
            results.append(result)

        except ApprovalNotFoundError:
            results.append({"approval_id": approval_id, "success": False, "error": "Approval request not found"})
        except ApprovalPermissionError:
            results.append(
                {"approval_id": approval_id, "success": False, "error": "Not authorized to respond to approval request"}
            )
        except ApprovalInvalidStatusError:
            results.append(
                {"approval_id": approval_id, "success": False, "error": "Approval request has an invalid status"}
            )
        except ApprovalOrphanedError:
            results.append(
                {"approval_id": approval_id, "success": False, "error": "Approval request is no longer active"}
            )
        except (RuntimeError, OSError):
            results.append({"approval_id": approval_id, "success": False, "error": "Failed to process approval"})

    successful = sum(result["success"] for result in results)
    failed = len(results) - successful

    return {
        "results": results,
        "total_processed": len(results),
        "successful": successful,
        "failed": failed,
        "bulk_status": bulk_request.status.value,
        "processed_by": current_user.user_id,
    }


class ToolApprovalContractsRequest(BaseModel):
    tool_names: list[str] = Field(..., min_length=1, max_length=100)


class ToolApprovalContract(BaseModel):
    tool_name: str
    approval_required: bool
    pre_authorizable: bool
    approval_fingerprint: str | None


@router.post("/tool-contracts", response_model=list[ToolApprovalContract], dependencies=[authorize(READ_ONLY)])
async def get_tool_approval_contracts(
    body: ToolApprovalContractsRequest,
    # The workflow engine asks with the owner's delegated workflow token (agent-chat scope).
    current_user: AuthenticatedPrincipal = Security(get_current_principal, scopes=[MACHINE_AGENT_CHAT_SCOPE]),
) -> list[ToolApprovalContract]:
    """Each tool's declared approval contract: whether an automation owner can pre-authorize it, and the fingerprint
    a grant records (the workflow engine stores it so a later approval-config change clears the grant)."""
    contracts: list[ToolApprovalContract] = []
    unknown: list[str] = []
    for name in body.tool_names:
        tool = tool_registry.get_tool(name)
        if tool is None:
            unknown.append(name)
            continue
        contracts.append(ToolApprovalContract(**approval_contract(name, getattr(tool, "approval_config", None))))
    if unknown:
        raise ApiError(400, ErrorCode.APPROVAL_TOOLS_UNKNOWN, f"Unknown tools: {sorted(unknown)}")
    return contracts
