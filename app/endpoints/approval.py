"""
Approval API Endpoints

FastAPI endpoints for managing human approval workflows in tool execution.
"""

from typing import List, Optional, Dict, Any
from datetime import datetime
from fastapi import APIRouter, HTTPException, Depends, Path, Query
from pydantic import BaseModel, Field

from framework.services.approval_manager import get_approval_manager
from framework.models.approval_models import (
    ApprovalRequest, ApprovalResponse, ApprovalStats,
    ApprovalRequestEvent, ApprovalResponseEvent
)
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Create router
router = APIRouter(prefix="/api/v1/approvals", tags=["approvals"])


# === Request/Response Models ===

class ApprovalResponseRequest(BaseModel):
    """Request model for responding to an approval."""
    status: str = Field(..., pattern="^(approved|denied)$")


class ApprovalListResponse(BaseModel):
    """Response model for listing approvals."""
    approvals: List[ApprovalRequest]
    total: int
    pending: int
    page: int
    page_size: int

class ApprovalSettings(BaseModel):
    """Global approval settings."""
    mode: str = Field("enforce", pattern="^(enforce|auto_approve)$")


class ApprovalStatsResponse(BaseModel):
    """Response model for approval statistics."""
    tool_id: str
    tool_name: str
    total_requests: int
    approved_count: int
    denied_count: int
    timeout_count: int
    bypassed_count: int


class ApprovalHistoryResponse(BaseModel):
    """Response model for approval history."""
    tool_id: str
    tool_name: str
    history: List[Dict[str, Any]]
    total: int


# === Authentication Dependencies ===

async def get_current_user() -> str:
    """
    Get current authenticated user.
    
    This is a placeholder - in production you'd integrate with your
    authentication system (JWT, session, etc.)
    """
    # TODO: Implement proper authentication
    return "system_user"


async def verify_approver_permissions(
    user_id: str = Depends(get_current_user),
    approval_id: str = None
) -> bool:
    """
    Verify that the current user can approve the given request.
    
    Args:
        user_id: Current user ID
        approval_id: Approval request ID
        
    Returns:
        True if user can approve
    """
    # TODO: Implement proper permission checking
    # For now, allow all authenticated users
    return True


# === API Endpoints ===

# Settings endpoints MUST come before dynamic /{approval_id} route to avoid shadowing
@router.get("/settings", response_model=ApprovalSettings)
async def get_approval_settings(
    user_id: str = Depends(get_current_user)
):
    """Get current approval settings."""
    try:
        manager = get_approval_manager()
        mode = getattr(manager, "approval_mode", "enforce")
        return ApprovalSettings(mode=mode)
    except Exception as e:
        logger.error(f"Failed to get approval settings: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/settings", response_model=ApprovalSettings)
async def update_approval_settings(
    settings: ApprovalSettings,
    user_id: str = Depends(get_current_user)
):
    """Update approval settings."""
    try:
        manager = get_approval_manager()
        setattr(manager, "approval_mode", settings.mode)
        logger.info(f"Updated approval_mode to {settings.mode}")
        return settings
    except Exception as e:
        logger.error(f"Failed to update approval settings: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/pending", response_model=ApprovalListResponse)
async def get_pending_approvals(
    user_id: str = Depends(get_current_user),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    tool_name: Optional[str] = Query(None, description="Filter by tool name")
):
    """
    Get all pending approval requests for the current user.
    
    Args:
        user_id: Current user ID (from auth)
        page: Page number for pagination
        page_size: Number of items per page
        tool_name: Optional tool name filter
        
    Returns:
        List of pending approval requests
    """
    try:
        approval_manager = get_approval_manager()
        
        # Get pending approvals
        pending_approvals = await approval_manager.get_pending_approvals(user_id)
        
        # Filter by tool name if provided
        if tool_name:
            pending_approvals = [
                approval for approval in pending_approvals 
                if approval.tool_name == tool_name
            ]
        
        # Pagination
        total = len(pending_approvals)
        start_idx = (page - 1) * page_size
        end_idx = start_idx + page_size
        paginated_approvals = pending_approvals[start_idx:end_idx]
        
        return ApprovalListResponse(
            approvals=paginated_approvals,
            total=total,
            pending=total,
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
    """
    try:
        approval_manager = get_approval_manager()
        
        # Get the approval request
        approval = approval_manager.pending_approvals.get(approval_id)
        
        if not approval:
            raise HTTPException(status_code=404, detail="Approval request not found")
        
        # Check if user can view this approval
        if approval.approvers and user_id not in approval.approvers:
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
    user_id: str = Depends(get_current_user),
    can_approve: bool = Depends(verify_approver_permissions)
):
    """
    Respond to an approval request (approve, deny, or modify).
    
    Args:
        approval_id: Approval request ID
        response_data: Approval response details
        user_id: Current user ID (from auth)
        can_approve: Whether user can approve (from permissions)
        
    Returns:
        Success confirmation
    """
    if not can_approve:
        raise HTTPException(status_code=403, detail="Not authorized to approve this request")
    
    try:
        approval_manager = get_approval_manager()
        
        # Create approval response
        approval_response = ApprovalResponse(
            request_id=approval_id,
            status=response_data.status,
            approver=user_id
        )
        
        # Submit the response
        success = await approval_manager.respond_to_approval(
            approval_id, 
            approval_response, 
            user_id
        )
        
        if not success:
            raise HTTPException(status_code=404, detail="Approval request not found or already processed")
        
        return {
            "success": True,
            "message": f"Approval request {response_data.status} successfully",
            "approval_id": approval_id,
            "status": response_data.status
        }
        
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
        success = await approval_manager.cancel_approval(approval_id, reason)
        
        if not success:
            raise HTTPException(status_code=404, detail="Approval request not found")
        
        return {
            "success": True,
            "message": "Approval request cancelled successfully",
            "approval_id": approval_id,
            "reason": reason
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
        stats = await approval_manager.get_approval_stats(tool_id)
        
        if not stats:
            raise HTTPException(status_code=404, detail="No approval statistics found for this tool")
        
        return ApprovalStatsResponse(
            tool_id=stats.tool_id,
            tool_name=stats.tool_name,
            total_requests=stats.total_requests,
            approved_count=stats.approved_count,
            denied_count=stats.denied_count,
            timeout_count=stats.timeout_count,
            bypassed_count=stats.bypassed_count
        )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get approval stats for tool {tool_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/tools/{tool_id}/history")
async def get_tool_approval_history(
    tool_id: str = Path(..., description="Tool ID"),
    user_id: str = Depends(get_current_user),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    status: Optional[str] = Query(None, description="Filter by status")
):
    """
    Get approval history for a specific tool.
    
    Args:
        tool_id: Tool ID
        user_id: Current user ID (from auth)
        page: Page number for pagination
        page_size: Number of items per page
        status: Optional status filter
        
    Returns:
        Tool approval history
    """
    try:
        # TODO: Implement approval history storage and retrieval
        # For now, return placeholder data
        
        history = [
            {
                "id": "hist_1",
                "timestamp": datetime.utcnow().isoformat(),
                "status": "approved",
                "approver": "admin",
                "arguments": {"param1": "value1"},
                "reason": "Standard approval"
            }
        ]
        
        return ApprovalHistoryResponse(
            tool_id=tool_id,
            tool_name="example_tool",
            history=history,
            total=len(history)
        )
        
    except Exception as e:
        logger.error(f"Failed to get approval history for tool {tool_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/dashboard/summary")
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
        total_pending = len(pending_approvals)
        high_priority = len([a for a in pending_approvals if a.context.get('risk_level') == 'high'])
        timeouts_soon = len([
            a for a in pending_approvals 
            if (datetime.utcnow() - a.timestamp).total_seconds() > (a.timeout - 300)  # 5 min warning
        ])
        
        return {
            "total_pending": total_pending,
            "high_priority": high_priority,
            "timeouts_soon": timeouts_soon,
            "user_id": user_id,
            "timestamp": datetime.utcnow().isoformat()
        }
        
    except Exception as e:
        logger.error(f"Failed to get approval dashboard summary: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/bulk-respond")
async def bulk_respond_to_approvals(
    approval_responses: List[Dict[str, Any]],
    user_id: str = Depends(get_current_user)
):
    """
    Respond to multiple approval requests in bulk.
    
    Args:
        approval_responses: List of approval responses
        user_id: Current user ID (from auth)
        
    Returns:
        Bulk response results
    """
    try:
        approval_manager = get_approval_manager()
        results = []
        
        for response_data in approval_responses:
            approval_id = response_data.get('approval_id')
            status = response_data.get('status')
            
            if not approval_id or not status:
                results.append({
                    "approval_id": approval_id,
                    "success": False,
                    "error": "Missing approval_id or status"
                })
                continue
            
            try:
                approval_response = ApprovalResponse(
                    request_id=approval_id,
                    status=status,
                    approver=user_id
                )
                
                success = await approval_manager.respond_to_approval(
                    approval_id, 
                    approval_response, 
                    user_id
                )
                
                results.append({
                    "approval_id": approval_id,
                    "success": success,
                    "status": status
                })
                
            except Exception as e:
                results.append({
                    "approval_id": approval_id,
                    "success": False,
                    "error": str(e)
                })
        
        return {
            "results": results,
            "total_processed": len(results),
            "successful": len([r for r in results if r["success"]]),
            "failed": len([r for r in results if not r["success"]])
        }
        
    except Exception as e:
        logger.error(f"Failed to process bulk approval responses: {e}")
        raise HTTPException(status_code=500, detail=str(e))