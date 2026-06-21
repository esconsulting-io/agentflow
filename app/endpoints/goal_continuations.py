"""Internal goal continuation callbacks."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Path

from app.endpoints.principal_guards import (
    MACHINE_GOAL_CONTINUATIONS_REQUEST_SCOPE,
    require_scoped_machine_principal,
)
from app.middleware.auth0_middleware import Auth0User, get_current_principal
from app.schemas.goals import GoalContinuationCallbackRequest, GoalOverviewResponse, goal_overview_response
from framework.goals.conversation_markers import goal_attention_marker_id, visible_goal_attention_marker
from framework.logging.enhanced_logger import get_logger
from framework.services.conversation_service import ConversationService
from framework.services.goal_continuation_runner import GoalContinuationFollowUpError, run_goal_continuation_follow_up
from framework.services.goal_service import GoalNotFoundError, GoalService, GoalServiceError

router = APIRouter(prefix="/internal/goals/continuations", tags=["internal-goals"])
logger = get_logger()


@router.post("/{continuation_id}/request", response_model=GoalOverviewResponse)
async def request_goal_continuation(
    request: GoalContinuationCallbackRequest,
    continuation_id: str = Path(..., min_length=1, max_length=255),
    current_principal: Auth0User = Depends(get_current_principal),
) -> GoalOverviewResponse:
    """Record a durable workflow callback request for a goal continuation."""
    require_scoped_machine_principal(
        current_principal,
        required_scope=MACHINE_GOAL_CONTINUATIONS_REQUEST_SCOPE,
        detail="Goal continuation request endpoint requires a machine principal.",
    )

    try:
        callback_record = await GoalService.record_continuation_request(
            continuation_id,
            request.to_continuation_request(),
        )
    except GoalNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except GoalServiceError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    snapshot = callback_record.snapshot
    if callback_record.should_run_follow_up:
        try:
            handled_snapshot = await run_goal_continuation_follow_up(callback_record)
        except GoalContinuationFollowUpError as exc:
            logger.error(
                "Goal continuation follow-up failed after callback was recorded",
                event="goal_continuation_follow_up_failed",
                data={
                    "goal_id": callback_record.snapshot.goal.id,
                    "conversation_id": callback_record.snapshot.goal.conversation_id,
                    "continuation_id": callback_record.continuation_id,
                    "event_type": callback_record.event_type,
                    "source_event_id": callback_record.source_event_id,
                },
                conversation_id=callback_record.snapshot.goal.conversation_id,
                exc_info=True,
            )
            raise HTTPException(
                status_code=503,
                detail="Goal continuation callback was recorded, but the goal could not be continued.",
            ) from exc
        if handled_snapshot is not None:
            snapshot = handled_snapshot

    events, continuations = await asyncio.gather(
        GoalService.list_recent_events(snapshot.goal.id, limit=20),
        GoalService.list_continuations(snapshot.goal.id, limit=20),
    )
    raw_marker = await ConversationService.get_marker(goal_attention_marker_id(snapshot.goal.id))
    marker = visible_goal_attention_marker(
        raw_marker,
        conversation_id=snapshot.goal.conversation_id,
        goal_id=snapshot.goal.id,
    )
    return goal_overview_response(
        conversation_id=snapshot.goal.conversation_id,
        snapshot=snapshot,
        events=events,
        continuations=continuations,
        attention_marker=marker,
    )
