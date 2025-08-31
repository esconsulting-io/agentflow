"""
Enhanced Approval API Endpoints

FastAPI endpoints for managing human approval workflows in tool execution.
Provides comprehensive approval management with better error handling.
"""

from typing import List, Optional, Dict, Any
from datetime import datetime
from fastapi import APIRouter, HTTPException, Depends, Path, Query, Body
from pydantic import BaseModel, Field

from framework.services.approval_manager import get_approval_manager
from framework.models.approval_models import (
    ApprovalRequest, ApprovalResponse, ApprovalStats, ApprovalStatus,
    ApprovalError, ApprovalNotFoundError, ApprovalPermissionError
)
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Create router
router = APIRouter(prefix="/api/v1/approvals", tags=["approvals"])


# === Request/Response Models ===

class ApprovalResponseRequest(BaseModel):
    """Request model for responding to an approval."""
    status: ApprovalStatus = Field(..., description="Approval decision")
    reason: Optional[str] = Field(None, description="Reason for the decision") 
    modified_arguments: Optional[Dict[str, Any]] = Field(None, description="Modified tool arguments")


class BulkApprovalRequest(BaseModel):
    """Request model for bulk approval operations."""
    approval_ids: List[str] = Field(..., description="List of approval request IDs")
    status: ApprovalStatus = Field(..., description="Status to apply to all")
    reason: Optional[str] = Field(None, description="Reason for bulk action")


class ApprovalListResponse(BaseModel):
    """Response model for listing approvals."""
    approvals: List[ApprovalRequest]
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
    bypassed_count: int
    cancelled_count: int
    auto_approved_count: int
    success_rate: float
    avg_response_time: float


class DashboardSummaryResponse(BaseModel):
    """Response model for approval dashboard summary."""
    total_pending: int
    high_priority: int
    expiring_soon: int
    total_today: int
    approval_rate: float
    avg_response_time: float


# === Authentication Dependencies ===

async def get_current_user() -> str:
    """
    Get current authenticated user.
    
    In production, integrate with your authentication system (JWT, session, etc.)
    """
    # TODO: Implement proper authentication
    return "system_user"


async def verify_approver_permissions(
    user_id: str = Depends(get_current_user),
    approval_id: Optional[str] = None
) -> str:
    """
    Verify that the current user can approve requests.
    
    Args:
        user_id: Current user ID
        approval_id: Optional approval request ID for specific permission check
        
    Returns:
        Validated user ID
        
    Raises:
        HTTPException: If user lacks permission
    """
    # TODO: Implement proper permission checking
    # For now, allow all authenticated users
    return user_id


# === API Endpoints ===

@router.get("/pending", response_model=ApprovalListResponse)
async def get_pending_approvals(
    user_id: str = Depends(get_current_user),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    tool_name: Optional[str] = Query(None, description="Filter by tool name"),
    risk_level: Optional[str] = Query(None, description="Filter by risk level"),
    include_expired: bool = Query(False, description="Include expired requests")
):
    """
    Get pending approval requests for the current user.
    
    Args:
        user_id: Current user ID (from auth)
        page: Page number for pagination
        page_size: Number of items per page
        tool_name: Optional tool name filter
        risk_level: Optional risk level filter
        include_expired: Whether to include expired requests
        
    Returns:
        Paginated list of pending approval requests
    """
    try:
        approval_manager = get_approval_manager()
        
        # Get pending approvals
        pending_approvals = await approval_manager.get_pending_approvals(
            approver_id=user_id,
            include_expired=include_expired
        )
        
        # Apply filters
        if tool_name:
            pending_approvals = [
                approval for approval in pending_approvals 
                if approval.tool_name.lower() == tool_name.lower()
            ]
            
        if risk_level:
            pending_approvals = [
                approval for approval in pending_approvals 
                if approval.risk_level.value.lower() == risk_level.lower()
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
            page_size=page_size
        )
        
    except Exception as e:
        logger.error(f"Failed to get pending approvals: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{approval_id}", response_model=ApprovalRequest)
async def get_approval_request(
    approval_id: str = Path(..., description="Approval request ID"),
    user_id: str = Depends(get_current_user)
):
    """
    Get a specific approval request by ID.
    
    Args:
        approval_id: Approval request ID
        user_id: Current user ID (from auth)
        
    Returns:
        Approval request details
        
    Raises:
        HTTPException: If request not found or user lacks permission
    """
    try:
        approval_manager = get_approval_manager()
        
        # Get the approval request
        approval = approval_manager.pending_requests.get(approval_id)
        
        if not approval:
            raise HTTPException(status_code=404, detail="Approval request not found")
        
        # Check if user can view this approval
        if approval.allowed_approvers and user_id not in approval.allowed_approvers:
            raise HTTPException(status_code=403, detail="Not authorized to view this approval")
        
        return approval
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get approval request {approval_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{approval_id}/respond")
async def respond_to_approval(
    response_data: ApprovalResponseRequest,
    approval_id: str = Path(..., description="Approval request ID"),
    user_id: str = Depends(verify_approver_permissions)
):
    """
    Respond to an approval request (approve, deny, etc.).
    
    Args:
        approval_id: Approval request ID
        response_data: Approval response details
        user_id: Current user ID (from auth)
        
    Returns:
        Success confirmation with response details
        
    Raises:
        HTTPException: If request not found, permission denied, or other error
    """
    try:
        approval_manager = get_approval_manager()
        
        # Submit the response
        success = await approval_manager.respond_to_approval(
            request_id=approval_id,
            status=response_data.status,
            approver_id=user_id,
            reason=response_data.reason,
            modified_arguments=response_data.modified_arguments
        )
        
        if not success:
            raise HTTPException(status_code=404, detail="Approval request not found or already processed")
        
        return {
            "success": True,
            "message": f"Approval request {response_data.status.value} successfully",
            "approval_id": approval_id,
            "status": response_data.status.value,
            "approver": user_id
        }
        
    except ApprovalNotFoundError:
        raise HTTPException(status_code=404, detail="Approval request not found")
    except ApprovalPermissionError:
        raise HTTPException(status_code=403, detail="Not authorized to approve this request")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to respond to approval {approval_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{approval_id}")
async def cancel_approval(
    approval_id: str = Path(..., description="Approval request ID"),
    reason: str = Query("Cancelled by user", description="Cancellation reason"),
    user_id: str = Depends(get_current_user)
):
    """
    Cancel a pending approval request.
    
    Args:
        approval_id: Approval request ID
        reason: Cancellation reason
        user_id: Current user ID (from auth)
        
    Returns:
        Success confirmation
    """
    try:
        approval_manager = get_approval_manager()
        
        # Cancel the approval
        success = await approval_manager.cancel_approval(
            request_id=approval_id, 
            reason=reason,
            canceller_id=user_id
        )
        
        if not success:
            raise HTTPException(status_code=404, detail="Approval request not found")
        
        return {
            "success": True,
            "message": "Approval request cancelled successfully",
            "approval_id": approval_id,
            "reason": reason,
            "cancelled_by": user_id
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to cancel approval {approval_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/tools/{tool_id}/stats", response_model=ApprovalStatsResponse)
async def get_tool_approval_stats(
    tool_id: str = Path(..., description="Tool ID"),
    user_id: str = Depends(get_current_user)
):
    """
    Get approval statistics for a specific tool.
    
    Args:
        tool_id: Tool ID
        user_id: Current user ID (from auth)
        
    Returns:
        Tool approval statistics
    """
    try:
        approval_manager = get_approval_manager()
        
        # Get tool stats
        stats = await approval_manager.get_approval_statistics(tool_id)
        
        if not stats:
            raise HTTPException(status_code=404, detail="No approval statistics found for this tool")
        
        return ApprovalStatsResponse(
            tool_id=stats.tool_id,
            tool_name=stats.tool_name,
            total_requests=stats.total_requests,
            approved_count=stats.approved_count,
            denied_count=stats.denied_count,
            timeout_count=stats.timeout_count,
            bypassed_count=stats.bypassed_count,
            cancelled_count=stats.cancelled_count,
            auto_approved_count=stats.auto_approved_count,
            success_rate=stats.success_rate,
            avg_response_time=stats.avg_response_time
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get approval stats for tool {tool_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/dashboard/summary", response_model=DashboardSummaryResponse)
async def get_approval_dashboard_summary(
    user_id: str = Depends(get_current_user)
):
    """
    Get summary data for approval dashboard.
    
    Args:
        user_id: Current user ID (from auth)
        
    Returns:
        Dashboard summary data
    """
    try:
        approval_manager = get_approval_manager()
        
        # Get pending approvals for user
        pending_approvals = await approval_manager.get_pending_approvals(user_id)
        
        # Calculate summary stats
        total_pending = len([a for a in pending_approvals if not a.is_expired()])
        high_priority = len([a for a in pending_approvals if a.risk_level.value == 'high'])
        
        # Count expiring soon (within 10 minutes)
        import time
        expiring_soon = len([
            a for a in pending_approvals 
            if a.time_remaining() < 600 and not a.is_expired()
        ])
        
        # Get all statistics for aggregation
        all_stats = await approval_manager.get_all_statistics()
        
        # Calculate aggregate metrics
        total_today = sum(
            stats.total_requests for stats in all_stats.values()
            if stats.last_request and 
            (datetime.utcnow() - stats.last_request).days == 0
        )
        
        # Overall approval rate
        if all_stats:
            total_requests = sum(stats.total_requests for stats in all_stats.values())
            total_approved = sum(
                stats.approved_count + stats.auto_approved_count 
                for stats in all_stats.values()
            )
            approval_rate = (total_approved / total_requests) if total_requests > 0 else 0.0
            
            # Average response time
            avg_response_time = sum(
                stats.avg_response_time * stats.total_requests 
                for stats in all_stats.values()
            ) / total_requests if total_requests > 0 else 0.0
        else:
            approval_rate = 0.0
            avg_response_time = 0.0
        
        return DashboardSummaryResponse(
            total_pending=total_pending,
            high_priority=high_priority,
            expiring_soon=expiring_soon,
            total_today=total_today,
            approval_rate=approval_rate,
            avg_response_time=avg_response_time
        )
        
    except Exception as e:
        logger.error(f"Failed to get approval dashboard summary: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/bulk-respond")
async def bulk_respond_to_approvals(
    bulk_request: BulkApprovalRequest,
    user_id: str = Depends(get_current_user)
):
    """
    Respond to multiple approval requests in bulk.
    
    Args:
        bulk_request: Bulk approval request data
        user_id: Current user ID (from auth)
        
    Returns:
        Bulk response results
    """
    try:
        approval_manager = get_approval_manager()
        results = []
        
        for approval_id in bulk_request.approval_ids:
            try:
                success = await approval_manager.respond_to_approval(
                    request_id=approval_id,
                    status=bulk_request.status,
                    approver_id=user_id,
                    reason=bulk_request.reason
                )
                
                results.append({
                    "approval_id": approval_id,
                    "success": success,
                    "status": bulk_request.status.value
                })
                
            except Exception as e:
                results.append({
                    "approval_id": approval_id,
                    "success": False,
                    "error": str(e)
                })
        
        successful = len([r for r in results if r.get("success", False)])
        failed = len(results) - successful
        
        return {
            "results": results,
            "total_processed": len(results),
            "successful": successful,
            "failed": failed,
            "bulk_status": bulk_request.status.value,
            "processed_by": user_id
        }
        
    except Exception as e:
        logger.error(f"Failed to process bulk approval responses: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/cleanup-expired")
async def cleanup_expired_approvals(
    user_id: str = Depends(get_current_user)
):
    """
    Clean up expired approval requests.
    
    Args:
        user_id: Current user ID (from auth)
        
    Returns:
        Cleanup summary
    """
    try:
        approval_manager = get_approval_manager()
        
        # Get expired requests before cleanup
        pending = await approval_manager.get_pending_approvals(include_expired=True)
        expired_before = len([a for a in pending if a.is_expired()])
        
        # Perform cleanup
        await approval_manager.cleanup_expired_requests()
        
        # Count remaining
        pending_after = await approval_manager.get_pending_approvals(include_expired=True)
        expired_after = len([a for a in pending_after if a.is_expired()])
        
        cleaned_up = expired_before - expired_after
        
        return {
            "success": True,
            "message": f"Cleaned up {cleaned_up} expired approval requests",
            "expired_before": expired_before,
            "expired_after": expired_after,
            "cleaned_up": cleaned_up,
            "performed_by": user_id
        }
        
    except Exception as e:
        logger.error(f"Failed to cleanup expired approvals: {e}")
        raise HTTPException(status_code=500, detail=str(e))