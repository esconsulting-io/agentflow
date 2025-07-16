"""
Cancellation Endpoints

This module provides endpoints for cancelling active agent executions:
- POST /cancel/{call_id} - Cancel a specific execution
- POST /cancel/all - Cancel all active executions
- GET /active-calls - Get list of active calls
"""

from fastapi import APIRouter, HTTPException, Path
from typing import List, Dict, Any

from framework.cancellation import cancel_call, cancel_all_calls, get_active_calls
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Create router
router = APIRouter(prefix="/cancel", tags=["cancellation"])

@router.post("/all")
async def cancel_all_executions():
    """
    Cancel all active executions.
    
    Returns:
        List of call IDs that were cancelled
    """
    try:
        cancelled_calls = await cancel_all_calls()
        
        logger.info(f"Cancellation requested for {len(cancelled_calls)} active calls")
        return {
            "success": True,
            "message": f"Cancellation requested for {len(cancelled_calls)} active calls",
            "cancelled_calls": cancelled_calls,
            "count": len(cancelled_calls)
        }
        
    except Exception as e:
        logger.error(f"Error cancelling all calls: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to cancel all calls: {str(e)}"
        )

@router.get("/active-calls")
async def get_active_executions():
    """
    Get list of currently active call IDs.
    
    Returns:
        List of active call IDs
    """
    try:
        active_calls = get_active_calls()
        
        return {
            "success": True,
            "active_calls": active_calls,
            "count": len(active_calls)
        }
        
    except Exception as e:
        logger.error(f"Error getting active calls: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to get active calls: {str(e)}"
        )

@router.post("/{call_id}")
async def cancel_execution(
    call_id: str = Path(..., description="The call ID of the execution to cancel")
):
    """
    Cancel a specific execution by call ID.
    
    Args:
        call_id: Unique identifier for the execution to cancel
        
    Returns:
        Success message if cancellation was requested, error if call not found
    """
    try:
        success = await cancel_call(call_id)
        
        if success:
            logger.info(f"Cancellation requested for call: {call_id}")
            return {
                "success": True,
                "message": f"Cancellation requested for call {call_id}",
                "call_id": call_id
            }
        else:
            logger.warning(f"Call not found for cancellation: {call_id}")
            raise HTTPException(
                status_code=404, 
                detail=f"Active call with ID '{call_id}' not found"
            )
            
    except Exception as e:
        logger.error(f"Error cancelling call {call_id}: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to cancel call: {str(e)}"
        ) 