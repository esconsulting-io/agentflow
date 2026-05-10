# pyright: reportArgumentType=false
"""
Cancellation Endpoints

This module provides endpoints for cancelling active agent executions:
- POST /cancel/{call_id} - Cancel a specific execution
- POST /cancel/run/{run_id} - Cancel a conversation run by lifecycle row
- POST /cancel/conversation-message - Cancel by conversation/message IDs
- POST /cancel/all - Cancel all active executions
- POST /cancel/background-task/{task_id} - Cancel a background async task
- GET /active-calls - Get list of active calls
"""

import asyncio
import contextlib
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field

from app.endpoints.principal_guards import MACHINE_CANCELLATIONS_SCOPE, require_user_or_scoped_machine_principal
from app.middleware.auth0_middleware import Auth0User, get_current_principal
from framework.batch.job_store import get_status, mark_cancelled, validate_async_job_access
from framework.cancellation import cancel_all_calls, cancel_call, get_active_calls, is_call_active
from framework.database.base import CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES, is_execution_request_part_type
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.services.access_control_service import require_conversation_access
from framework.services.conversation_service import ConversationService
from framework.services.execution_service import ExecutionService

logger = get_logger()

router = APIRouter(
    prefix="/cancel",
    tags=["cancellation"],
)


async def get_cancellation_principal(
    current_principal: Auth0User = Depends(get_current_principal),
) -> Auth0User:
    """Authenticate cancellation APIs, including scoped M2M delegated-user calls."""
    require_user_or_scoped_machine_principal(
        current_principal,
        required_scope=MACHINE_CANCELLATIONS_SCOPE,
        detail="Machine principals require the 'agentflow:cancellations' scope for cancellation APIs.",
    )
    return current_principal


class CancelConversationMessageRequest(BaseModel):
    """Request payload for cancelling a run before the root call id is known client-side."""

    conversation_id: str = Field(..., min_length=1)
    message_id: str = Field(..., min_length=1)


async def _cancel_conversation_run(
    run_id: str,
    current_user: Auth0User,
    *,
    conversation_access_checked: bool = False,
) -> dict[str, Any]:
    """Cancel a conversation run using its server-side lifecycle row."""
    run = await ConversationService.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"Conversation run '{run_id}' not found")

    if not conversation_access_checked:
        await require_conversation_access(run.conversation_id, current_user.auth0_user_id)
    if run.user_id and run.user_id != current_user.auth0_user_id:
        raise HTTPException(status_code=403, detail="Not authorized to cancel this conversation run")

    if run.status == "cancelled":
        return {
            "success": True,
            "message": f"Conversation run '{run_id}' is already cancelled",
            "run_id": run_id,
            "conversation_id": run.conversation_id,
            "message_id": run.message_id,
            "root_call_id": run.root_call_id,
            "status": "cancelled",
            "fully_cancelled": True,
        }
    if run.status in {"completed", "failed"}:
        raise HTTPException(
            status_code=409,
            detail=f"Conversation run '{run_id}' is already {run.status} and cannot be cancelled",
        )
    if not run.root_call_id:
        raise HTTPException(
            status_code=409,
            detail=f"Conversation run '{run_id}' does not have a cancellation handle yet",
        )

    success = await cancel_call(
        run.root_call_id,
        tenant=current_user.tenant_name,
        user_id=current_user.auth0_user_id,
    )
    if not success:
        fresh_run = await ConversationService.get_run(run_id)
        fresh_status = fresh_run.status if fresh_run is not None else "unknown"
        if fresh_status == "cancelled":
            return {
                "success": True,
                "message": f"Conversation run '{run_id}' is already cancelled",
                "run_id": run_id,
                "conversation_id": run.conversation_id,
                "message_id": run.message_id,
                "root_call_id": run.root_call_id,
                "status": "cancelled",
                "fully_cancelled": True,
            }
        if fresh_status in {"completed", "failed"}:
            raise HTTPException(
                status_code=409,
                detail=f"Conversation run '{run_id}' is already {fresh_status} and cannot be cancelled",
            )
        raise HTTPException(
            status_code=409,
            detail=f"Conversation run '{run_id}' is not active yet; retry shortly",
        )

    try:
        await _mark_active_execution_children_cancelled(
            run.root_call_id,
            tenant=current_user.tenant_name,
            user_id=current_user.auth0_user_id,
        )
    except (RuntimeError, OSError) as e:
        logger.warning(f"Failed to mark cancelled child execution parts for {run.root_call_id}: {e}")

    fully_cancelled = False
    for _ in range(4):
        if not await is_call_active(run.root_call_id):
            fully_cancelled = True
            break
        await asyncio.sleep(0.25)

    logger.info(
        f"Cancellation requested for conversation run {run_id} "
        f"(root_call_id={run.root_call_id}, fully_cancelled={fully_cancelled})"
    )
    return {
        "success": True,
        "message": f"Cancellation requested for conversation run {run_id}",
        "run_id": run_id,
        "conversation_id": run.conversation_id,
        "message_id": run.message_id,
        "root_call_id": run.root_call_id,
        "status": "cancellation_requested",
        "fully_cancelled": fully_cancelled,
    }


async def _mark_active_execution_children_cancelled(
    root_call_id: str,
    *,
    tenant: str | None = None,
    user_id: str | None = None,
) -> int:
    """Mark active execution request parts under a cancelled root call as cancelled."""
    db = await get_database()
    root_parts = await db.get_parts_by_call_id(root_call_id)
    if not root_parts:
        return 0

    conversation_id = root_parts[0].conversation_id
    # Cancellation cares about runtime execution state, not UI visibility:
    # rows whose turn was just cascade-replaced by a regenerate may still
    # be ``running`` / ``processing`` and need their cancel tokens flipped.
    all_parts = await db.get_conversation_parts(conversation_id, limit=None, include_replaced=True)
    cancelled_count = 0

    for part in all_parts:
        if part.root_call_id != root_call_id:
            continue
        if not is_execution_request_part_type(part.part_type):
            continue
        if part.status not in {"queued", "running", "processing"}:
            continue
        child_call_id = (getattr(part, "call_id", None) or part.id or "").strip()
        if child_call_id:
            with contextlib.suppress(Exception):
                await cancel_call(child_call_id, tenant=tenant, user_id=user_id)
            job_prefix = "sub_agent" if part.part_type == "sub_agent_request" else "tool"
            with contextlib.suppress(Exception):
                await mark_cancelled(
                    f"{job_prefix}_{child_call_id}",
                    reason="Root execution was cancelled by user request",
                )
        updated = await db.update_conversation_part(part.id, {"status": "cancelled"}, touch_conversation=True)
        if updated is not None:
            cancelled_count += 1

    return cancelled_count


async def cancel_active_runs_for_conversation(
    conversation_id: str,
    *,
    tenant: str | None = None,
    user_id: str | None = None,
    settle_timeout_seconds: float = 1.0,
) -> list[str]:
    """Cancel every in-flight conversation run on ``conversation_id``.

    Used by the regenerate flow: before cascade-replacing a turn's parts
    we must flip the cancel token on any still-running root call so its
    tools stop firing side effects and its assistant text stops streaming
    into rows that are about to be marked replaced.

    Returns the list of root_call_ids whose cancellation was requested.
    Best-effort: we wait briefly for graceful shutdown but do not block
    the caller indefinitely.
    """
    runs = await ConversationService.list_runs(
        conversation_id,
        statuses=tuple(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES),
    )
    cancelled_root_call_ids: list[str] = []
    for run in runs:
        root_call_id = (run.root_call_id or "").strip()
        if not root_call_id:
            continue
        with contextlib.suppress(Exception):
            requested = await cancel_call(root_call_id, tenant=tenant, user_id=user_id)
            if requested:
                cancelled_root_call_ids.append(root_call_id)
                with contextlib.suppress(Exception):
                    await _mark_active_execution_children_cancelled(root_call_id, tenant=tenant, user_id=user_id)

    if not cancelled_root_call_ids:
        return []

    deadline = asyncio.get_running_loop().time() + max(0.0, settle_timeout_seconds)
    pending = list(cancelled_root_call_ids)
    while pending and asyncio.get_running_loop().time() < deadline:
        still_active: list[str] = []
        for call_id in pending:
            if await is_call_active(call_id):
                still_active.append(call_id)
        pending = still_active
        if pending:
            await asyncio.sleep(0.05)

    if pending:
        logger.warning(
            f"Active runs did not settle before regenerate cascade for {conversation_id}: still_active={pending}"
        )
    return cancelled_root_call_ids


@router.post("/all")
async def cancel_all_executions(
    current_user: Auth0User = Depends(get_cancellation_principal),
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
            await _mark_active_execution_children_cancelled(
                call_id,
                tenant=current_user.tenant_name,
                user_id=current_user.auth0_user_id,
            )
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
    current_user: Auth0User = Depends(get_cancellation_principal),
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


@router.post("/run/{run_id}")
async def cancel_conversation_run(
    run_id: str = Path(..., description="The server-side conversation run ID"),
    current_user: Auth0User = Depends(get_cancellation_principal),
):
    """Cancel an active conversation run by run ID."""
    return await _cancel_conversation_run(run_id, current_user)


@router.post("/conversation-message")
async def cancel_conversation_message(
    request: CancelConversationMessageRequest,
    current_user: Auth0User = Depends(get_cancellation_principal),
):
    """Cancel the newest open run for a conversation/message pair."""
    await require_conversation_access(request.conversation_id, current_user.auth0_user_id)
    # Filter `message_id` in SQL so a conversation with many active runs cannot
    # bury the target row past a pagination ceiling.
    matching_runs = await ConversationService.list_runs(
        request.conversation_id,
        statuses=("queued", "running", "waiting_for_user"),
        message_id=request.message_id,
    )
    if not matching_runs:
        raise HTTPException(
            status_code=404,
            detail=(
                "No active conversation run found for "
                f"conversation_id='{request.conversation_id}' and message_id='{request.message_id}'"
            ),
        )
    # ``list_runs`` orders by ``updated_at`` for the inbox view, but "newest open run"
    # for cancellation must be the most recently *started* one — sort explicitly.
    # `started_at` is NOT NULL on `conversation_runs` (migration 0040 sets a
    # `now()` server default), so queued rows still have a comparable value.
    newest_run = max(matching_runs, key=lambda run: run.started_at)
    return await _cancel_conversation_run(newest_run.id, current_user, conversation_access_checked=True)


@router.post("/background-task/{task_id}")
async def cancel_background_task(
    task_id: str = Path(..., description="The task_id / job_id of the background task to cancel"),
    current_user: Auth0User = Depends(get_cancellation_principal),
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
    current_user: Auth0User = Depends(get_cancellation_principal),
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
            await _mark_active_execution_children_cancelled(
                call_id,
                tenant=current_user.tenant_name,
                user_id=current_user.auth0_user_id,
            )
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
