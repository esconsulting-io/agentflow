"""
Cancellation Endpoints

This module provides endpoints for cancelling active agent executions:
- POST /cancel/{call_id} - Cancel a specific execution
- POST /cancel/all - Cancel all active executions
- GET /active-calls - Get list of active calls
"""

from fastapi import APIRouter, Depends, HTTPException, Path

from framework.cancellation import cancel_all_calls, cancel_call, get_active_calls
from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import Auth0User, get_current_user

logger = get_logger()

router = APIRouter(
    prefix="/cancel",
    tags=["cancellation"],
)


@router.post("/all")
async def cancel_all_executions(
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Cancel all active executions.

    Returns:
        List of call IDs that were cancelled
    """
    cancelled_calls = await cancel_all_calls()

    logger.info(f"Cancellation requested for {len(cancelled_calls)} active calls")
    return {
        "success": True,
        "message": f"Cancellation requested for {len(cancelled_calls)} active calls",
        "cancelled_calls": cancelled_calls,
        "count": len(cancelled_calls),
    }


@router.get("/active-calls")
async def get_active_executions(
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Get list of currently active call IDs.

    Returns:
        List of active call IDs
    """
    active_calls = get_active_calls()

    return {
        "success": True,
        "active_calls": active_calls,
        "count": len(active_calls),
    }


@router.post("/{call_id}")
async def cancel_execution(
    call_id: str = Path(..., description="The call ID of the execution to cancel"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Cancel a specific execution by call ID.

    Args:
        call_id: Unique identifier for the execution to cancel

    Returns:
        Success message if cancellation was requested, error if call not found
    """
    success = await cancel_call(call_id)

    if success:
        logger.info(f"Cancellation requested for call: {call_id}")
        return {
            "success": True,
            "message": f"Cancellation requested for call {call_id}",
            "call_id": call_id,
        }
    else:
        logger.warning(f"Call not found for cancellation: {call_id}")
        raise HTTPException(status_code=404, detail=f"Active call with ID '{call_id}' not found")
