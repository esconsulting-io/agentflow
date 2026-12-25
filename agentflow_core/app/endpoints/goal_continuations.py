"""Internal goal continuation callbacks."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Path

from agentflow_core.agents.goal_wake import wake_goal
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import authorize, machine_scope
from agentflow_core.app.endpoints.principal_guards import (
    MACHINE_GOAL_CONTINUATIONS_REQUEST_SCOPE,
)
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.app.schemas.goals import (
    GoalContinuationCallbackRequest,
    GoalOverviewResponse,
    goal_overview_response,
)
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database import clock as database_clock
from agentflow_core.error_codes import ErrorCode
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.conversation_markers import goal_attention_marker_id, visible_goal_attention_marker
from agentflow_core.goals.errors import GoalContinuationFollowUpEnqueueError, GoalNotFoundError, GoalServiceError
from agentflow_core.goals.wake_types import WakeReason
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger

router = APIRouter(prefix="/internal/goals/continuations", tags=["internal-goals"])
logger = get_logger()


@router.post("/{continuation_id}/request", response_model=GoalOverviewResponse)
async def request_goal_continuation(
    request: GoalContinuationCallbackRequest,
    continuation_id: str = Path(..., min_length=1, max_length=255),
    current_principal: AuthenticatedPrincipal = authorize(
        machine_scope(MACHINE_GOAL_CONTINUATIONS_REQUEST_SCOPE), principal=Depends(get_current_principal)
    ),
) -> GoalOverviewResponse:
    """Record a workflow callback and enqueue durable goal follow-up.

    The response acknowledges the queued continuation. Follow-up work runs in the batch worker and updates the goal
    snapshot after resume completes.
    """
    try:
        continuation = await GoalService.get_continuation(continuation_id)
        wake = await wake_goal(
            continuation.goal_id,
            reason=WakeReason.EVENT_FIRED,
            payload=request.model_dump(exclude_unset=True),
            continuation_id=continuation_id,
        )
        if wake.record is None:
            raise GoalServiceError("Event wake did not record a continuation request")
        callback_record = wake.record
    except GoalNotFoundError as exc:
        raise ApiError(404, ErrorCode.GOAL_NOT_FOUND, str(exc)) from exc
    except GoalServiceError as exc:
        raise ApiError(409, ErrorCode.GOAL_STATE_CONFLICT, str(exc)) from exc
    except GoalContinuationFollowUpEnqueueError as exc:
        logger.error(
            "Goal continuation callback could not be queued",
            event="goal_continuation_callback_queue_failed",
            data={
                "continuation_id": continuation_id,
                "idempotency_key": request.idempotency_key,
                "source_event_id": request.source_event_id,
            },
            exc_info=True,
        )
        raise ApiError(
            503, ErrorCode.GOAL_CALLBACK_UNAVAILABLE, "Goal continuation callback could not be queued."
        ) from exc

    snapshot = callback_record.snapshot
    events, continuations = await asyncio.gather(
        GoalService.list_recent_events(snapshot.goal.id, limit=20),
        GoalService.list_continuations(snapshot.goal.id, limit=20),
    )
    timeline_total = events[-1].sequence
    raw_marker = await ConversationService.get_marker(goal_attention_marker_id(snapshot.goal.id))
    marker = visible_goal_attention_marker(
        raw_marker,
        conversation_id=snapshot.goal.conversation_id,
        goal_id=snapshot.goal.id,
    )
    return goal_overview_response(
        conversation_id=snapshot.goal.conversation_id,
        snapshot=snapshot,
        reference_time=await database_clock.utc_now(),
        timeline_total=timeline_total,
        events=events,
        continuations=continuations,
        attention_marker=marker,
    )
