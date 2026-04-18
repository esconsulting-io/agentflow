# pyright: reportArgumentType=false
"""
Cancellation Endpoints

This module provides endpoints for cancelling active agent executions:
- POST /cancel/{call_id} - Cancel a specific execution
- POST /cancel/all - Cancel all active executions
- POST /cancel/background-task/{task_id} - Cancel a background async task
- GET /active-calls - Get list of active calls
"""

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Path

from framework.batch.job_store import get_status, mark_cancelled, validate_async_job_access
from framework.cancellation import cancel_all_calls, cancel_call, get_active_calls, is_call_active
from framework.database.base import is_execution_request_part_type
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.services.execution_service import ExecutionService

logger = get_logger()

router = APIRouter(
    prefix="/cancel",
    tags=["cancellation"],
)


async def _mark_active_execution_children_cancelled(root_call_id: str) -> int:
    """Mark active execution request parts under a cancelled root call as cancelled."""
    db = await get_database()
    root_parts = await db.get_parts_by_call_id(root_call_id)
    if not root_parts:
        return 0

    conversation_id = root_parts[0].conversation_id
    all_parts = await db.get_conversation_parts(conversation_id, limit=None)
    cancelled_count = 0

    for part in all_parts:
        if part.root_call_id != root_call_id:
            continue
        if not is_execution_request_part_type(part.part_type):
            continue
        if part.status not in {"queued", "running", "processing"}:
            continue
        updated = await db.update_conversation_part(part.part_id, {"status": "cancelled"})
        if updated is not None:
            cancelled_count += 1

    if cancelled_count:
        await db.update_conversation(conversation_id, {})

    return cancelled_count


@router.post("/all")
async def cancel_all_executions(
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Cancel all active executions.

    Returns:
        List of call IDs that were cancelled
    """
    cancelled_calls = await cancel_all_calls(
        tenant=current_user.tenant_name,
        user_id=current_user.auth0_user_id,
    )
    for call_id in cancelled_calls:
        try:
            await _mark_active_execution_children_cancelled(call_id)
        except (RuntimeError, OSError) as e:
            logger.warning(f"Failed to mark cancelled child execution parts for {call_id}: {e}")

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
    active_calls = await get_active_calls(
        tenant=current_user.tenant_name,
        user_id=current_user.auth0_user_id,
    )

    return {
        "success": True,
        "active_calls": active_calls,
        "count": len(active_calls),
    }


@router.post("/background-task/{task_id}")
async def cancel_background_task(
    task_id: str = Path(..., description="The task_id / job_id of the background task to cancel"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Cancel a queued or running background async task (tool_async / sub_agent_async)."""
    job = await get_status(task_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Background task '{task_id}' not found")

    try:
        metadata = validate_async_job_access(job, current_user.auth0_user_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    status = str(job.get("status") or "")
    if status == "cancelled":
        return {
            "success": True,
            "task_id": task_id,
            "status": "cancelled",
            "message": f"Background task '{task_id}' is already cancelled",
        }
    if status in {"completed", "failed"}:
        raise HTTPException(
            status_code=409,
            detail=f"Background task '{task_id}' is already {status} and cannot be cancelled",
        )

    config = metadata.get("config", {}) if isinstance(metadata, dict) else {}
    tool_call_id = config.get("tool_call_id")

    if status == "queued":
        cancelled = await mark_cancelled(task_id)
        if not cancelled:
            fresh = await get_status(task_id)
            fresh_status = str(fresh.get("status") or "unknown") if fresh else "unknown"
            raise HTTPException(
                status_code=409,
                detail=f"Background task '{task_id}' could not be cancelled from state '{fresh_status}'",
            )

        if isinstance(tool_call_id, str) and tool_call_id.strip():
            try:
                await ExecutionService.update_execution_part_status(tool_call_id.strip(), "cancelled")
            except (RuntimeError, OSError) as e:
                logger.warning(f"Failed to update execution part status for {tool_call_id}: {e}")

        logger.info(
            "Queued background task cancelled", extra={"task_id": task_id, "user_id": current_user.auth0_user_id}
        )
        return {
            "success": True,
            "task_id": task_id,
            "status": "cancelled",
            "message": f"Background task '{task_id}' has been cancelled",
        }

    if not isinstance(tool_call_id, str) or not tool_call_id.strip():
        raise HTTPException(
            status_code=409,
            detail=f"Background task '{task_id}' is missing a cancellation handle",
        )

    cancellation_requested = await cancel_call(
        tool_call_id.strip(),
        tenant=current_user.tenant_name,
        user_id=current_user.auth0_user_id,
    )
    if not cancellation_requested:
        fresh = await get_status(task_id)
        fresh_status = str(fresh.get("status") or "unknown") if fresh else "unknown"
        if fresh_status == "cancelled":
            return {
                "success": True,
                "task_id": task_id,
                "status": "cancelled",
                "message": f"Background task '{task_id}' is already cancelled",
            }
        if fresh_status in {"completed", "failed"}:
            raise HTTPException(
                status_code=409,
                detail=f"Background task '{task_id}' is already {fresh_status} and cannot be cancelled",
            )
        raise HTTPException(
            status_code=409,
            detail=f"Background task '{task_id}' is running but has no active cancellation handle",
        )

    logger.info(
        "Background task cancellation requested",
        extra={"task_id": task_id, "tool_call_id": tool_call_id.strip(), "user_id": current_user.auth0_user_id},
    )
    return {
        "success": True,
        "task_id": task_id,
        "status": "cancellation_requested",
        "message": f"Cancellation requested for background task '{task_id}'",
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
    success = await cancel_call(
        call_id,
        tenant=current_user.tenant_name,
        user_id=current_user.auth0_user_id,
    )

    if success:
        try:
            await _mark_active_execution_children_cancelled(call_id)
        except (RuntimeError, OSError) as e:
            logger.warning(f"Failed to mark cancelled child execution parts for {call_id}: {e}")

        # Quick poll to see if deregistration already happened (max 1s)
        fully_cancelled = False
        for _ in range(4):
            if not await is_call_active(call_id):
                fully_cancelled = True
                break
            await asyncio.sleep(0.25)

        logger.info(f"Cancellation requested for call: {call_id} (fully_cancelled={fully_cancelled})")
        return {
            "success": True,
            "message": f"Cancellation requested for call {call_id}",
            "call_id": call_id,
            "fully_cancelled": fully_cancelled,
        }
    else:
        logger.warning(f"Call not found for cancellation: {call_id}")
        raise HTTPException(status_code=404, detail=f"Active call with ID '{call_id}' not found")
