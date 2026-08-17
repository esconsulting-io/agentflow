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
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field

from app.endpoints.principal_guards import MACHINE_CANCELLATIONS_SCOPE, require_user_or_scoped_machine_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from framework.batch.job_store import get_status, mark_cancelled, validate_async_job_access
from framework.cancellation import ACTIVE_CALLS, cancel_all_calls, cancel_call, get_active_calls, is_call_active
from framework.database.base import CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import ApprovalRequest
from framework.models.executable import EventType
from framework.security.redaction import redact_value
from framework.services.access_control_service import require_conversation_access
from framework.services.agent_chat_runtime import conversation_interaction_marker_id
from framework.services.approval_manager import get_approval_manager
from framework.services.conversation_service import ConversationService
from framework.services.execution_contract import TERMINAL_OUTCOME_USER_STOPPED, is_execution_request_part_type
from framework.services.execution_service import ExecutionService
from framework.services.system_events import SystemEventKind, write_system_event
from framework.utils.datetime_utils import utc_now_naive

logger = get_logger()

router = APIRouter(
    prefix="/cancel",
    tags=["cancellation"],
)

# Maps the internal ``scope`` tag to its human-readable label for both the
# rendered event body and the SPA timeline ``trigger_display``. ``call`` =
# single-execution cancel, ``run`` = conversation-run cancel (also used by
# ``cancel_conversation_message`` since that path delegates to the run cancel),
# ``all`` = ``cancel_all_executions``.
_SCOPE_LABELS = {
    "call": "execution",
    "run": "conversation run",
    "all": "executions for this conversation",
}


_SYSTEM_EVENT_WRITE_TIMEOUT_SECONDS = 2.0
CONVERSATION_WRITE_ACCESS_LEVEL = "editor"
_ROOT_EXECUTION_CANCELLATION_REASON = "Root execution was cancelled by user request"


async def _record_cancelled_approval_projections(
    approvals: list[ApprovalRequest],
    *,
    conversation_id: str,
    root_call_id: str,
) -> None:
    """Persist terminal timeline events and retire attention markers."""
    approvals_with_calls = [approval for approval in approvals if approval.call_id]
    if not approvals_with_calls:
        return

    try:
        first_seq = await ConversationService.reserve_conversation_part_seq_block(
            conversation_id,
            block_size=len(approvals_with_calls),
        )
    except Exception:  # noqa: BLE001 - marker retirement must still run
        logger.warning("Failed to reserve cancelled approval event sequences", exc_info=True)
        first_seq = None
    for offset, approval in enumerate(approvals_with_calls):
        call_id = approval.call_id
        assert call_id is not None
        if first_seq is not None:
            try:
                await ExecutionService.record_interaction_event(
                    conversation_id=conversation_id,
                    call_id=call_id,
                    root_call_id=root_call_id,
                    event_type=EventType.APPROVAL_CANCELLED.value,
                    payload={
                        "id": approval.id,
                        "tool_name": approval.tool_name,
                        "reason": _ROOT_EXECUTION_CANCELLATION_REASON,
                    },
                    seq=first_seq + offset,
                    parent_call_id=call_id,
                    part_id=f"cancelled_approval_{approval.id}",
                    extra_metadata={
                        "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED,
                        "execution_status": "cancelled",
                    },
                )
            except Exception:  # noqa: BLE001 - durable approval cancellation already succeeded
                logger.warning(f"Failed to persist cancelled approval event {approval.id}", exc_info=True)
        try:
            await ConversationService.resolve_marker(
                conversation_interaction_marker_id(conversation_id, "needs_approval", approval.id)
            )
        except Exception:  # noqa: BLE001 - durable approval cancellation already succeeded
            logger.warning(f"Failed to resolve cancelled approval marker {approval.id}", exc_info=True)


async def _record_user_cancellation_event(
    *,
    conversation_id: str,
    cancelled_call_ids: list[str],
    scope: Literal["call", "run", "all"],
    triggered_by_user_id: str,
    root_call_id: str | None = None,
    run_id: str | None = None,
) -> bool:
    """Best-effort write of a ``system_event`` describing a user cancellation.

    The event is durable and surfaces in the agent's next-turn rendered context
    via ``history_rebuilder``'s ``SYSTEM_EVENT_PART_TYPES`` path, and in the SPA
    timeline on cold reload via ``timeline_service`` rendering. The event row
    is always written at the top of the conversation (``parent_call_id=None``)
    because ``timeline_service._extract_system_events`` only surfaces system
    events whose root parts the timeline visits — nesting the row under the
    cancelled call would hide it from the SPA forever.

    Content is wrapped in the standard ``<system_events><user_cancellation>``
    envelope via ``system_event_block`` so ``conversation_memory`` recognizes
    it as a system event (not a real user turn) during pruning and
    summarization. ``extra_metadata`` uses the codebase's canonical
    ``trigger_type`` / ``trigger_display`` keys so the SPA timeline renders it
    without bespoke handling.

    The rendered body never includes ``triggered_by_user_id`` — that value is
    an Auth0 sub like ``auth0|abc123`` and the event content is replayed back
    to the LLM as a user-role message on every subsequent turn. In multi-user
    conversations (workflow-triggered runs where the owner differs from the
    cancel actor) the LLM could otherwise echo that sub back to another user.
    The sub is retained in ``extra_metadata.triggered_by_user_id`` for audit
    only — that field is not part of the LLM-visible content.

    Idempotent via a deterministic ``part_id`` keyed on the cancelled execution
    handle plus the current epoch millisecond — re-cancels within the same
    millisecond UPSERT in place, later cancellations get their own row.
    Failures are swallowed so we never break the cancel response, and the
    write itself is bounded by ``_SYSTEM_EVENT_WRITE_TIMEOUT_SECONDS`` so a
    slow database does not block the response.

    Returns ``True`` when the durable write completed, ``False`` on timeout or
    exception. Callers surface this on the cancel response as
    ``system_event_written`` so the SPA can skip its refresh-replace step when
    the in-memory synthesized pill is the only surviving signal.
    """
    try:
        now = utc_now_naive()
        scope_label = _SCOPE_LABELS.get(scope, scope)
        body = f"User cancelled the in-flight {scope_label} at {now.isoformat()} UTC."
        if cancelled_call_ids:
            body += f" Cancelled call IDs: {', '.join(cancelled_call_ids)}."
        trigger_display = f"User cancelled {scope_label}"
        identity_key = root_call_id or run_id or (cancelled_call_ids[0] if cancelled_call_ids else conversation_id)
        part_id = f"user_cancel_{identity_key}_{int(now.timestamp() * 1000)}"
        await asyncio.wait_for(
            write_system_event(
                conversation_id=conversation_id,
                part_id=part_id,
                kind=SystemEventKind.USER_CANCELLATION,
                trigger_display=trigger_display,
                body=body,
                metadata={
                    "cancelled_call_ids": cancelled_call_ids,
                    "cancelled_at": now.isoformat(),
                    "scope": scope,
                    "triggered_by_user_id": triggered_by_user_id,
                    "root_call_id": root_call_id,
                    "run_id": run_id,
                },
                parent_call_id=None,
                root_call_id=None,
            ),
            timeout=_SYSTEM_EVENT_WRITE_TIMEOUT_SECONDS,
        )
        return True
    except TimeoutError:
        logger.warning(
            f"user_cancellation system_event write timed out for {conversation_id} after "
            f"{_SYSTEM_EVENT_WRITE_TIMEOUT_SECONDS}s",
            event="user_cancellation_event_write_timeout",
            data={
                "conversation_id": conversation_id,
                "scope": scope,
                "timeout_seconds": _SYSTEM_EVENT_WRITE_TIMEOUT_SECONDS,
            },
        )
        return False
    except Exception as exc:  # noqa: BLE001 — system_event is best-effort; never break the cancel response
        logger.warning(
            f"Failed to record user_cancellation system_event for {conversation_id}: {redact_value(str(exc))}",
            event="user_cancellation_event_write_failed",
            data={"conversation_id": conversation_id, "scope": scope, "error": redact_value(str(exc))},
        )
        return False


async def get_cancellation_principal(
    current_principal: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AuthenticatedPrincipal:
    """Authenticate cancellation APIs, including scoped M2M delegated-user calls."""
    require_user_or_scoped_machine_principal(
        current_principal,
        required_scope=MACHINE_CANCELLATIONS_SCOPE,
        detail="Machine principals require the 'agentflow:cancellations' scope for cancellation APIs.",
    )
    return current_principal


class CancelConversationMessageRequest(BaseModel):
    """Request payload for cancelling a run before the root call id is known client-side."""

    conversation_id: str = Field(..., min_length=1, max_length=128)
    message_id: str = Field(..., min_length=1, max_length=128)


async def _cancel_conversation_run(
    run_id: str,
    current_user: AuthenticatedPrincipal,
    *,
    conversation_access_checked: bool = False,
) -> dict[str, Any]:
    """Cancel a conversation run using its server-side lifecycle row."""
    run = await ConversationService.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"Conversation run '{run_id}' not found")

    if not conversation_access_checked:
        await require_conversation_access(
            run.conversation_id,
            current_user.user_id,
            required_access_level=CONVERSATION_WRITE_ACCESS_LEVEL,
        )
    if run.user_id and run.user_id != current_user.user_id:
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
            # No new event is written for an already-cancelled run — the
            # original cancel already wrote (or attempted) one.
            "system_event_written": False,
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
        user_id=current_user.user_id,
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
                # No new event is written when we race a concurrent cancel —
                # the winner already attempted the durable write.
                "system_event_written": False,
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

    await _safe_mark_children_cancelled(
        run.root_call_id,
        tenant=current_user.tenant_name,
        user_id=current_user.user_id,
    )

    system_event_written = await _record_user_cancellation_event(
        conversation_id=run.conversation_id,
        cancelled_call_ids=[run.root_call_id],
        scope="run",
        triggered_by_user_id=current_user.user_id,
        root_call_id=run.root_call_id,
        run_id=run_id,
    )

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
        "system_event_written": system_event_written,
    }


async def _mark_active_execution_children_cancelled(
    root_call_id: str,
    *,
    tenant: str | None = None,
    user_id: str | None = None,
) -> int:
    """Mark active execution request parts under a cancelled root call as cancelled.

    ``cancel_call`` and ``mark_cancelled`` return ``False`` on the legitimate
    no-op case (unknown call_id / non-cancellable job status); real DB or
    Redis failures raise. We tolerate per-child raises so one child's hiccup
    doesn't strand sibling cancels in the same loop.
    """
    db = await get_database()
    root_parts = await db.get_parts_by_call_id(root_call_id)
    if root_parts:
        conversation_id = root_parts[0].conversation_id
    else:
        run = await ConversationService.get_run_by_root_call_id(root_call_id)
        if run is None:
            return 0
        conversation_id = run.conversation_id
    # Cancellation cares about runtime execution state, not UI visibility:
    # rows whose turn was just cascade-replaced by a regenerate may still
    # be queued/running and need their cancel tokens flipped.
    all_parts = await db.get_conversation_parts(conversation_id, limit=None, include_replaced=True)
    cancelled_count = 0
    approval_call_ids: set[str] = set()

    for part in all_parts:
        if part.root_call_id != root_call_id:
            continue
        scoped_call_id = (getattr(part, "call_id", None) or "").strip()
        if scoped_call_id:
            approval_call_ids.add(scoped_call_id)
        if not is_execution_request_part_type(part.part_type):
            continue
        child_call_id = (getattr(part, "call_id", None) or part.id or "").strip()
        if part.status not in {"queued", "running"}:
            continue
        try:
            if child_call_id:
                await cancel_call(child_call_id, tenant=tenant, user_id=user_id)
                job_prefix = "sub_agent" if part.part_type == "sub_agent_request" else "tool"
                await mark_cancelled(
                    f"{job_prefix}_{child_call_id}",
                    reason=_ROOT_EXECUTION_CANCELLATION_REASON,
                )
            updated = await db.update_conversation_part(
                part.id,
                {"status": "cancelled"},
                bump_conversation_activity=True,
            )
        except Exception as exc:  # noqa: BLE001 — per-child best-effort; raising would strand sibling cancels
            logger.warning(
                f"Failed to cancel child execution part {part.id} under root {root_call_id}: {redact_value(str(exc))}"
            )
            continue
        if updated is not None:
            cancelled_count += 1

    if approval_call_ids:
        try:
            cancelled_approvals = await get_approval_manager().cancel_pending_approvals_for_calls(
                approval_call_ids,
                conversation_id=conversation_id,
                canceller_id=user_id or "system",
                reason=_ROOT_EXECUTION_CANCELLATION_REASON,
            )
            await _record_cancelled_approval_projections(
                cancelled_approvals,
                conversation_id=conversation_id,
                root_call_id=root_call_id,
            )
        except Exception:  # noqa: BLE001 - root cancellation already succeeded
            logger.warning(f"Failed to cancel approvals under root {root_call_id}", exc_info=True)

    return cancelled_count


async def _safe_mark_children_cancelled(
    root_call_id: str,
    *,
    tenant: str | None = None,
    user_id: str | None = None,
) -> None:
    """Best-effort wrapper around ``_mark_active_execution_children_cancelled``.

    The root ``cancel_call`` has already succeeded by the time we reach here;
    flipping child part-row statuses is cleanup, so a DB hiccup must not turn
    a successful cancel into a 500.
    """
    try:
        await _mark_active_execution_children_cancelled(root_call_id, tenant=tenant, user_id=user_id)
    except Exception as exc:  # noqa: BLE001 — child cleanup is best-effort; root cancel already succeeded
        logger.warning(f"Failed to mark cancelled child execution parts for {root_call_id}: {redact_value(str(exc))}")


async def cancel_active_runs_for_conversation(
    conversation_id: str,
    *,
    tenant: str | None = None,
    user_id: str | None = None,
    origin_type: str | None = None,
    settle_timeout_seconds: float = 1.0,
) -> list[str]:
    """Cancel matching in-flight conversation runs on ``conversation_id``.

    Used by the regenerate flow: before cascade-replacing a turn's parts
    we must flip the cancel token on any still-running root call so its
    tools stop firing side effects and its assistant text stops streaming
    into rows that are about to be marked replaced.

    ``origin_type`` limits cancellation to one service-owned run category.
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
        if origin_type is not None and run.metadata.get("origin_type") != origin_type:
            continue
        root_call_id = (run.root_call_id or "").strip()
        if not root_call_id:
            continue
        requested = await cancel_call(root_call_id, tenant=tenant, user_id=user_id)
        if requested:
            cancelled_root_call_ids.append(root_call_id)
            await _safe_mark_children_cancelled(root_call_id, tenant=tenant, user_id=user_id)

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
            "Active conversation runs did not settle after cancellation request",
            event="conversation_run_cancellation_not_settled",
            data={"conversation_id": conversation_id, "root_call_ids": pending},
        )
    return cancelled_root_call_ids


@router.post("/all")
async def cancel_all_executions(
    current_user: AuthenticatedPrincipal = Depends(get_cancellation_principal),
):
    """
    Cancel all active executions.

    Returns:
        List of call IDs that were cancelled
    """
    cancelled_calls = await cancel_all_calls(
        tenant=current_user.tenant_name,
        user_id=current_user.user_id,
    )
    db = await get_database()
    # ``cancel_all_calls`` returns every registered call_id (tools and
    # sub-agents register themselves alongside their root MainAgent call), so
    # we collapse children onto their root_call_id before writing the event.
    # Each affected conversation gets a single system_event whose
    # ``cancelled_call_ids`` lists only roots — matching the "roots only"
    # contract the SPA timeline renders against.
    roots_by_conversation: dict[str, list[str]] = {}
    seen_root_by_conversation: dict[str, set[str]] = {}
    for call_id in cancelled_calls:
        await _safe_mark_children_cancelled(
            call_id,
            tenant=current_user.tenant_name,
            user_id=current_user.user_id,
        )

        try:
            parts = await db.get_parts_by_call_id(call_id)
        except Exception as exc:  # noqa: BLE001 — best-effort lookup; cancel succeeded regardless
            logger.warning(f"Failed to resolve conversation for cancelled call {call_id}: {redact_value(str(exc))}")
            continue
        if not parts:
            continue
        conversation_id = parts[0].conversation_id
        # ``root_call_id`` is set on every part; on a root's own request part
        # it equals ``call_id``. Falling back to ``call_id`` covers legacy
        # rows that never populated ``root_call_id``.
        root_call_id = parts[0].root_call_id or call_id
        seen_roots = seen_root_by_conversation.setdefault(conversation_id, set())
        if root_call_id in seen_roots:
            continue
        seen_roots.add(root_call_id)
        roots_by_conversation.setdefault(conversation_id, []).append(root_call_id)

    # ``system_event_written`` is true only when every per-conversation event
    # landed. The SPA uses this to decide whether to keep its synthesized pill
    # (a partial write means at least one conversation has no durable event,
    # so the SPA must hold onto its in-memory pill for both).
    all_events_written = True
    for conversation_id, conv_root_call_ids in roots_by_conversation.items():
        event_written = await _record_user_cancellation_event(
            conversation_id=conversation_id,
            cancelled_call_ids=conv_root_call_ids,
            scope="all",
            triggered_by_user_id=current_user.user_id,
        )
        if not event_written:
            all_events_written = False

    logger.info(f"Cancellation requested for {len(cancelled_calls)} active calls")
    return {
        "success": True,
        "message": f"Cancellation requested for {len(cancelled_calls)} active calls",
        "cancelled_calls": cancelled_calls,
        "count": len(cancelled_calls),
        "system_event_written": all_events_written,
    }


@router.get("/active-calls")
async def get_active_executions(
    current_user: AuthenticatedPrincipal = Depends(get_cancellation_principal),
):
    """
    Get list of currently active call IDs.

    Returns:
        List of active call IDs
    """
    active_calls = await get_active_calls(
        tenant=current_user.tenant_name,
        user_id=current_user.user_id,
    )

    return {
        "success": True,
        "active_calls": active_calls,
        "count": len(active_calls),
    }


@router.post("/run/{run_id}")
async def cancel_conversation_run(
    run_id: str = Path(..., description="The server-side conversation run ID", min_length=1, max_length=128),
    current_user: AuthenticatedPrincipal = Depends(get_cancellation_principal),
):
    """Cancel an active conversation run by run ID."""
    return await _cancel_conversation_run(run_id, current_user)


@router.post("/conversation-message")
async def cancel_conversation_message(
    request: CancelConversationMessageRequest,
    current_user: AuthenticatedPrincipal = Depends(get_cancellation_principal),
):
    """Cancel the newest open run for a conversation/message pair."""
    await require_conversation_access(
        request.conversation_id,
        current_user.user_id,
        required_access_level=CONVERSATION_WRITE_ACCESS_LEVEL,
    )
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
    task_id: str = Path(
        ...,
        description="The task_id / job_id of the background task to cancel",
        min_length=1,
        max_length=128,
    ),
    current_user: AuthenticatedPrincipal = Depends(get_cancellation_principal),
):
    """Cancel a queued or running background async task (tool_async / sub_agent_async)."""
    job = await get_status(task_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Background task '{task_id}' not found")

    try:
        metadata = validate_async_job_access(job, current_user.user_id)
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
            except Exception as exc:  # noqa: BLE001 — best-effort row flip; mark_cancelled already succeeded
                logger.warning(f"Failed to update execution part status for {tool_call_id}: {redact_value(str(exc))}")

        logger.info("Queued background task cancelled", extra={"task_id": task_id, "user_id": current_user.user_id})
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
        user_id=current_user.user_id,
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
        extra={"task_id": task_id, "tool_call_id": tool_call_id.strip(), "user_id": current_user.user_id},
    )
    return {
        "success": True,
        "task_id": task_id,
        "status": "cancellation_requested",
        "message": f"Cancellation requested for background task '{task_id}'",
    }


@router.post("/{call_id}")
async def cancel_execution(
    call_id: str = Path(..., description="The call ID of the execution to cancel", min_length=1, max_length=128),
    current_user: AuthenticatedPrincipal = Depends(get_cancellation_principal),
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
        user_id=current_user.user_id,
    )

    if not success:
        logger.warning(f"Call not found for cancellation: {call_id}")
        raise HTTPException(status_code=404, detail=f"Active call with ID '{call_id}' not found")

    await _safe_mark_children_cancelled(
        call_id,
        tenant=current_user.tenant_name,
        user_id=current_user.user_id,
    )

    # Resolve owning conversation for the durable system_event write.
    # Persisted parts are the common case once any ``agent_text`` row has
    # landed; the conversation_runs fallback covers cancels issued before
    # the first part is written. The ``ACTIVE_CALLS`` membership check
    # short-circuits a DB roundtrip for fully orphan call_ids — the
    # registry records (tenant, user_id) ownership but not conversation_id,
    # so we still consult conversation_runs for the durable mapping.
    db = await get_database()
    conversation_id: str | None = None
    try:
        parts = await db.get_parts_by_call_id(call_id)
    except Exception as exc:  # noqa: BLE001 — best-effort lookup; cancel succeeded regardless
        logger.warning(f"Failed to resolve conversation for cancelled call {call_id}: {redact_value(str(exc))}")
        parts = []
    if parts:
        conversation_id = parts[0].conversation_id
    elif call_id in ACTIVE_CALLS:
        try:
            run = await ConversationService.get_run_by_root_call_id(call_id)
        except Exception as exc:  # noqa: BLE001 — best-effort lookup; cancel succeeded regardless
            logger.warning(f"Failed to look up conversation_run for cancelled call {call_id}: {redact_value(str(exc))}")
            run = None
        if run is not None:
            conversation_id = run.conversation_id
        else:
            logger.debug(
                f"No conversation_run found for cancelled call {call_id}; skipping user_cancellation event",
                event="user_cancellation_conversation_unresolved",
                data={"call_id": call_id},
            )
    else:
        logger.debug(
            f"No conversation resolvable for cancelled call {call_id}; skipping user_cancellation event",
            event="user_cancellation_conversation_unresolved",
            data={"call_id": call_id},
        )

    system_event_written = False
    if conversation_id is not None:
        system_event_written = await _record_user_cancellation_event(
            conversation_id=conversation_id,
            cancelled_call_ids=[call_id],
            scope="call",
            triggered_by_user_id=current_user.user_id,
            root_call_id=call_id,
        )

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
        "system_event_written": system_event_written,
    }
