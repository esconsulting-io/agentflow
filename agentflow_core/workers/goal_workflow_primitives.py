"""Goal-mode waits backed by internal timers and external event workflows."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from agentflow_core.batch.goal_timer_jobs import enqueue_goal_timer
from agentflow_core.database.connection import get_database
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.errors import GoalServiceError
from agentflow_core.goals.goal_workflow_cancellation import cancel_goal_external_wait
from agentflow_core.goals.models import (
    GoalCheckpoint,
    GoalContinuationCreate,
    GoalContinuationData,
)
from agentflow_core.goals.wake_types import WakeReason
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.workflow_events import (
    GoalWorkflowPrimitiveType,
    WorkflowEventWaitHandle,
    durable_workflow_event_provider,
    require_workflow_event_provider,
)
from agentflow_core.utils.async_tasks import await_cancellation_safe
from agentflow_core.utils.db_session import write_scope
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.validation import validate_exact_string
from agentflow_core.workers.goal_wait_setup import (
    _TOOL_NAME,
    GoalWorkflowPrimitiveResult,
    _event_transport,
    _json_object,
    _primitive,
    _timer_branches,
    build_goal_external_wait_request,
    request_durable_goal_wait,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from agentflow_core.goals.service_support import (
        GoalCheckpointMutation as _GoalCheckpointMutation,
        GoalContinuationMutation as _GoalContinuationMutation,
    )

FAILED_SETUP_CLEANUP_TIMEOUT_SECONDS = 5.0
logger = get_logger()


async def request_goal_workflow_primitive(
    payload: GoalContinuationCreate,
    *,
    primitive: GoalWorkflowPrimitiveType,
    config: JsonObject,
    user_id: str,
) -> GoalWorkflowPrimitiveResult:
    """Create one continuation and arm its timer and event transports."""
    primitive_value = _primitive(primitive)
    config_payload = _json_object(config, "config")
    user_id_value = validate_exact_string(
        user_id,
        field_name="user_id",
        tool_name=_TOOL_NAME,
        max_length=255,
    )
    event_transport = _event_transport(config_payload)
    if event_transport is None:
        return await _request_internal_timer_wait(
            payload,
            primitive=primitive_value,
            config=config_payload,
            user_id=user_id_value,
        )

    if durable_workflow_event_provider() is not None:
        return await request_durable_goal_wait(
            payload, primitive=primitive_value, config=config_payload, user_id=user_id_value
        )
    continuation = await GoalService.create_continuation(payload)
    updated_continuation = continuation
    captured_workflow_run_id: str | None = None
    wait_checkpoint_started = False
    try:
        if event_transport is not None:
            event_primitive, event_config = event_transport
            if continuation.workflow_run_id is None:
                workflow_entry = await start_goal_external_wait(
                    continuation,
                    primitive=event_primitive,
                    config=event_config,
                    user_id=user_id_value,
                )
                workflow_run_id = workflow_entry.workflow_run_id
                captured_workflow_run_id = workflow_run_id
                workflow_id = workflow_entry.workflow_id
                updated_continuation = await GoalService.record_continuation_workflow_link(
                    continuation.id,
                    workflow_id=workflow_id,
                    workflow_run_id=workflow_run_id,
                )
        for branch_id, run_after in _timer_branches(
            continuation,
            config=config_payload,
        ):
            await enqueue_goal_timer(
                goal_id=continuation.goal_id,
                conversation_id=continuation.conversation_id,
                continuation_id=continuation.id,
                branch_id=branch_id,
                reason=WakeReason.TIMER_FIRED.value,
                payload={"branch_id": branch_id, "purpose": continuation.summary},
                user_id=user_id_value,
                run_after=run_after,
            )

        current_snapshot = await GoalService.get_goal(updated_continuation.goal_id)
        if current_snapshot is None:
            raise GoalServiceError(f"Goal {updated_continuation.goal_id} not found")
        wait_checkpoint_started = True
        snapshot = await GoalService.record_checkpoint(
            updated_continuation.goal_id,
            GoalCheckpoint(
                expected_version=current_snapshot.goal.version,
                outcome="wait",
                actor_type="workflow" if updated_continuation.workflow_run_id is not None else "system",
                actor_id=updated_continuation.workflow_run_id or "goal_timer",
                summary=updated_continuation.summary,
                status_message=updated_continuation.summary,
                expected_fire_at=updated_continuation.expected_fire_at,
                source_event_id=updated_continuation.workflow_run_id or updated_continuation.id,
                idempotency_key=f"goal_primitive_wait:{updated_continuation.id}",
                metadata={
                    "continuation_id": updated_continuation.id,
                    "primitive": primitive_value,
                    **(
                        {
                            "workflow_id": updated_continuation.workflow_id,
                            "workflow_run_id": updated_continuation.workflow_run_id,
                        }
                        if updated_continuation.workflow_run_id is not None
                        else {}
                    ),
                },
            ),
        )
        if snapshot.goal.status != "waiting":
            raise GoalServiceError("Goal wait checkpoint did not mark the goal as waiting")
    except (Exception, asyncio.CancelledError) as failure:
        if isinstance(failure, asyncio.CancelledError) and (
            wait_checkpoint_started or continuation.workflow_run_id is not None
        ):
            # Checkpoint commit may already have succeeded, or this is a retry of a linked wait.
            # Caller cancellation is not evidence that the accepted external wait should be withdrawn.
            raise
        try:
            await await_cancellation_safe(
                asyncio.wait_for(
                    _close_failed_primitive_request(
                        updated_continuation,
                        captured_workflow_run_id=captured_workflow_run_id,
                    ),
                    timeout=FAILED_SETUP_CLEANUP_TIMEOUT_SECONDS,
                )
            )
        except Exception as cleanup_error:  # noqa: BLE001 - preserve the original setup failure/cancellation.
            logger.warning(
                "Goal wait setup cleanup did not finish",
                event="goal_wait.setup_cleanup_failed",
                data={
                    "continuation_id": updated_continuation.id,
                    "workflow_run_id": captured_workflow_run_id or updated_continuation.workflow_run_id,
                    "error_type": type(cleanup_error).__name__,
                },
                exc_info=True,
            )
        raise

    return GoalWorkflowPrimitiveResult(
        continuation=updated_continuation,
        snapshot=snapshot,
    )


async def _request_internal_timer_wait(
    payload: GoalContinuationCreate,
    *,
    primitive: GoalWorkflowPrimitiveType,
    config: dict[str, Any],
    user_id: str,
) -> GoalWorkflowPrimitiveResult:
    """Publish a continuation, all timer jobs and the waiting checkpoint in one transaction."""
    created, mutation, checkpoint = await _persist_internal_timer_wait(
        payload, primitive=primitive, config=config, user_id=user_id
    )
    await GoalService._publish_continuation_creation(created)
    await GoalService._publish_goal_checkpoint(mutation, checkpoint)
    return GoalWorkflowPrimitiveResult(continuation=created.continuation, snapshot=mutation.snapshot)


async def _persist_internal_timer_wait(
    payload: GoalContinuationCreate,
    *,
    primitive: GoalWorkflowPrimitiveType,
    config: dict[str, Any],
    user_id: str,
    session: AsyncSession | None = None,
) -> tuple[_GoalContinuationMutation, _GoalCheckpointMutation, GoalCheckpoint]:
    """Write the wait in one transaction (the caller's when joined); the caller publishes after the commit."""
    db = await get_database()
    async with write_scope(db, session) as session:
        created = await GoalService._create_continuation_in_session(session, payload)
        continuation = created.continuation
        branches = _timer_branches(continuation, config=config)
        if not branches:
            raise GoalServiceError("An internal goal wait requires at least one timer branch")
        for branch_id, run_after in branches:
            await enqueue_goal_timer(
                goal_id=continuation.goal_id,
                conversation_id=continuation.conversation_id,
                continuation_id=continuation.id,
                branch_id=branch_id,
                reason=WakeReason.TIMER_FIRED.value,
                payload={"branch_id": branch_id, "purpose": continuation.summary},
                user_id=user_id,
                run_after=run_after,
                session=session,
            )
        checkpoint = GoalCheckpoint(
            expected_version=created.goal.version,
            outcome="wait",
            actor_type="system",
            actor_id="goal_timer",
            summary=continuation.summary,
            status_message=continuation.summary,
            expected_fire_at=continuation.expected_fire_at,
            source_event_id=continuation.id,
            idempotency_key=f"goal_primitive_wait:{continuation.id}",
            metadata={"continuation_id": continuation.id, "primitive": primitive},
        )
        mutation = await GoalService._record_checkpoint_in_session(session, continuation.goal_id, checkpoint)
        if mutation.snapshot.goal.status != "waiting":
            raise GoalServiceError("Goal wait checkpoint did not mark the goal as waiting")
    return created, mutation, checkpoint


async def start_goal_external_wait(
    continuation: GoalContinuationData,
    *,
    primitive: GoalWorkflowPrimitiveType,
    config: JsonObject,
    user_id: str,
) -> WorkflowEventWaitHandle:
    """Ask the configured provider to compile and arm an external event wait."""
    request = build_goal_external_wait_request(continuation, primitive=primitive, config=config, user_id=user_id)
    return await require_workflow_event_provider().start_external_wait(request)


async def _close_failed_primitive_request(
    continuation: GoalContinuationData,
    *,
    captured_workflow_run_id: str | None,
) -> None:
    try:
        # Close local eligibility first: a slow/unavailable provider must not keep the goal waiting forever.
        await GoalService.close_continuation(
            continuation.id,
            status="failed",
            actor_type="system",
            actor_id="goal_workflow_primitives",
        )
    except Exception:  # noqa: BLE001 - still try the known remote cancellation, within the same deadline.
        await _cancel_unlinked_wait(continuation, captured_workflow_run_id=captured_workflow_run_id)
        raise
    # Cancellation is not caught above: a spent cleanup deadline must not start more provider I/O.
    await _cancel_unlinked_wait(continuation, captured_workflow_run_id=captured_workflow_run_id)


async def _cancel_unlinked_wait(
    continuation: GoalContinuationData,
    *,
    captured_workflow_run_id: str | None,
) -> None:
    # Linked transports are cancelled by close_continuation after its commit. This handle was accepted
    # remotely but not linked, so its known instance still needs explicit compensation.
    if continuation.workflow_run_id is None and captured_workflow_run_id is not None:
        await cancel_goal_external_wait(
            workflow_run_id=captured_workflow_run_id,
            reason="AgentFlow goal workflow primitive setup failed before a wait checkpoint was recorded.",
        )
