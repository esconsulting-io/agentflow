"""
Enhanced Approval API Endpoints

FastAPI endpoints for managing user approval workflows in tool execution.
Provides comprehensive approval management with better error handling.
"""

from dataclasses import asdict
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response, Security
from pydantic import BaseModel, Field, field_validator

from app.api_errors import ApiError
from app.authorization import CALLER_OWNED, READ_ONLY, TENANT_ADMIN, authorize
from app.endpoints.principal_guards import MACHINE_AGENT_CHAT_SCOPE, require_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal, get_current_user
from framework.error_codes import ErrorCode
from framework.models.approval_models import (
    ApprovalArgumentsLockedError,
    ApprovalDecisionOutcome,
    ApprovalInvalidStatusError,
    ApprovalNotFoundError,
    ApprovalOrphanedError,
    ApprovalPermissionError,
    ApprovalRequest,
    ApprovalStatus,
)
from framework.services.approval_manager import get_approval_manager
from framework.services.approval_statistics import ApprovalStatisticsUnavailable
from framework.services.artifact_service import ArtifactService
from framework.services.tool_pre_authorization import approval_contract
from framework.tools.registry import tool_registry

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


@router.get("/pending", response_model=ApprovalListResponse)
async def get_pending_approvals(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    tool_name: str | None = Query(None, description="Filter by tool name"),
    include_expired: bool = Query(False, description="Include expired requests"),
):
    """
    Get pending approval requests for the current user.

    Args:
        current_user: Authenticated user from JWT token
        page: Page number for pagination
        page_size: Number of items per page
        tool_name: Optional tool name filter
        include_expired: Whether to include expired requests

    Returns:
        Paginated list of pending approval requests
    """
    approval_manager = get_approval_manager()

    # Get pending approvals
    pending_approvals = await approval_manager.get_pending_approvals(
        approver_id=current_user.user_id, include_expired=include_expired
    )

    # Apply filters
    if tool_name:
        pending_approvals = [
            approval for approval in pending_approvals if approval.tool_name.lower() == tool_name.lower()
        ]

    # Count expired requests
    expired_count = sum(1 for a in pending_approvals if a.is_expired())

    # Pagination
    total = len(pending_approvals)
    start_idx = (page - 1) * page_size
    end_idx = start_idx + page_size
    paginated_approvals = pending_approvals[start_idx:end_idx]

    return ApprovalListResponse(
        approvals=paginated_approvals,
        total=total,
        pending=total - expired_count,
        expired=expired_count,
        page=page,
        page_size=page_size,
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
        raise ApiError(404, ErrorCode.NOT_FOUND, "Approval request not found")

    # Check if user can view this approval
    if approval.user_id != current_user.user_id:
        raise ApiError(403, ErrorCode.PERMISSION_DENIED, "Not authorized to view this approval")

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
        raise ApiError(404, ErrorCode.NOT_FOUND, "Approval request not found") from None
    except ApprovalPermissionError:
        raise ApiError(403, ErrorCode.PERMISSION_DENIED, "Not authorized to respond to this approval") from None
    except (ApprovalInvalidStatusError, ApprovalArgumentsLockedError) as exc:
        raise ApiError(422, ErrorCode.REQUEST_INVALID, str(exc)) from None
    except ApprovalOrphanedError:
        outcome = ApprovalDecisionOutcome.REJECTED

    if outcome == ApprovalDecisionOutcome.REJECTED:
        resolved = await ArtifactService.get_approval_response(approval_id)
        if resolved is None:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "approval_resolution_pending",
                    "message": "The approval decision could not be confirmed. Try again shortly.",
                },
            )
        raise HTTPException(
            status_code=409,
            detail={
                "code": "approval_resolved",
                "message": "The approval request has already resolved.",
                "approval_status": resolved.status.value,
                "approval_wait_ms": None
                # Execution-stop bounds are available in timeline hydration, not this decision conflict.
                if resolved.status in {ApprovalStatus.CANCELLED, ApprovalStatus.ORPHANED, ApprovalStatus.TIMEOUT}
                or resolved.response_time_seconds is None
                else round(resolved.response_time_seconds * 1000),
            },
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
        raise ApiError(403, ErrorCode.PERMISSION_DENIED, "Not authorized to cancel this approval") from None
    except ApprovalOrphanedError as exc:
        raise ApiError(409, ErrorCode.CONFLICT, str(exc)) from exc

    if outcome == ApprovalDecisionOutcome.REJECTED:
        if await approval_manager.get_approval_request(approval_id) is None:
            raise ApiError(404, ErrorCode.NOT_FOUND, "Approval request not found")
        raise ApiError(409, ErrorCode.CONFLICT, "Approval request is unavailable or already processed")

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
        raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, str(exc), headers={"Retry-After": "30"}) from exc

    if not stats:
        raise ApiError(404, ErrorCode.NOT_FOUND, "No approval statistics found for this tool")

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
        raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, str(exc), headers={"Retry-After": "30"}) from exc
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
        raise ApiError(400, ErrorCode.BAD_REQUEST, f"Unknown tools: {sorted(unknown)}")
    return contracts
