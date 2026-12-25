"""Start, inspect and control conversation goals."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from fastapi.exceptions import RequestValidationError

from agentflow_core.agents.goal_background_run_guard import GoalBackgroundRunInFlightError
from agentflow_core.agents.goal_check_now_jobs import GoalCheckNowAlreadyQueuedError, enqueue_goal_check_now
from agentflow_core.agents.goal_start_follow_up import (
    create_and_enqueue_goal_start_follow_up,
    create_goal_start_follow_up_run,
    record_goal_start_follow_up_failure,
    run_goal_start_follow_up,
)
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.conversation_access import require_conversation_access
from agentflow_core.app.conversations.conversation_title_generation import (
    generate_title_background,
    log_title_generation_error,
)
from agentflow_core.app.endpoints import eval_environment as eval_environment_guards
from agentflow_core.app.endpoints.cancellation import cancel_active_runs_for_conversation
from agentflow_core.app.endpoints.conversation_principal import (
    ConversationWriter,
    get_conversation_principal,
)
from agentflow_core.app.endpoints.conversation_views import (
    _require_conversation_mutation_access,
    goal_overview_for_snapshot,
)
from agentflow_core.app.endpoints.execution_principal import get_execution_principal
from agentflow_core.app.endpoints.knowledge_base_scope import bind_knowledge_base_scope_authority
from agentflow_core.app.schemas.goals import (
    GoalActionRequest,
    GoalEventsResponse,
    GoalOverviewResponse,
    GoalStartRequest,
    GoalUpdateRequest,
    goal_event_responses,
)
from agentflow_core.context.tool_context import get_knowledge_base_scope
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.context import eval_environment_scope
from agentflow_core.execution.model_policy_snapshot import runtime_model_policy_overlay_scope
from agentflow_core.execution.scoped_runtime import capture_runtime_model_policy_overlay
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.budget_context import GOAL_BUDGET_CONTEXT_METADATA_KEY, goal_budget_context_payload
from agentflow_core.goals.errors import (
    ActiveGoalConflictError,
    GoalDeadlineNotFutureError,
    GoalNotFoundError,
    GoalServiceError,
    GoalVersionConflictError,
)
from agentflow_core.goals.feature_policy import GoalFeatureDisabledError, require_goal_feature_enabled
from agentflow_core.goals.knowledge_base_context import (
    GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY,
    goal_knowledge_base_scope_payload,
)
from agentflow_core.goals.models import GoalSnapshot
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.async_tasks import fire_and_forget

logger = get_logger()

router = APIRouter()


async def _run_conversation_goal_action(
    *,
    conversation_id: str,
    current_user: AuthenticatedPrincipal,
    payload: GoalActionRequest | None,
    action: Callable[..., Awaitable[GoalSnapshot]],
) -> GoalOverviewResponse:
    _require_goal_feature_tenant(current_user)
    conversation = await _require_conversation_mutation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="editor",
    )

    if not conversation:
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, f"Conversation {conversation_id} not found")

    try:
        snapshot = await action(
            conversation_id,
            user_id=current_user.user_id,
            status_message=payload.status_message if payload is not None else None,
        )
    except GoalNotFoundError as exc:
        raise ApiError(404, ErrorCode.GOAL_NOT_FOUND, str(exc)) from exc
    except GoalServiceError as exc:
        raise ApiError(409, ErrorCode.GOAL_STATE_CONFLICT, str(exc)) from exc

    return await goal_overview_for_snapshot(
        conversation_id=conversation_id,
        snapshot=snapshot,
        user_id=current_user.user_id,
    )


def _require_goal_feature_tenant(current_user: AuthenticatedPrincipal) -> None:
    try:
        require_goal_feature_enabled(current_user.tenant_name)
    except GoalFeatureDisabledError as exc:
        raise ApiError(403, ErrorCode.GOAL_FEATURE_DISABLED, str(exc)) from exc


@router.post("/{conversation_id}/goal", response_model=GoalOverviewResponse, status_code=201)
async def start_conversation_goal(
    http_request: Request,
    payload: GoalStartRequest,
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = ConversationWriter,
    eval_environment: Annotated[str | None, Header(alias="X-AgentFlow-Eval-Environment")] = None,
) -> GoalOverviewResponse:
    """Start and activate a goal for the conversation side panel."""
    if eval_environment is not None:
        # Older runners use this route with the machine-only eval header.

        eval_environment_guards.require_goal_seed_environment(current_user, eval_environment)
    return await start_authorized_conversation_goal(
        http_request, payload, conversation_id, current_user, eval_environment
    )


async def start_authorized_conversation_goal(
    http_request: Request,
    payload: GoalStartRequest,
    conversation_id: str,
    current_user: AuthenticatedPrincipal,
    eval_environment: str | None,
) -> GoalOverviewResponse:
    current_user = await get_execution_principal(http_request, current_user)
    _require_goal_feature_tenant(current_user)
    conversation = await _require_conversation_mutation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="editor",
    )

    if not conversation:
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, f"Conversation {conversation_id} not found")
    if not conversation.agent_id:
        raise ApiError(400, ErrorCode.GOAL_AGENT_REQUIRED, "Conversation goal start requires an agent.")
    await bind_knowledge_base_scope_authority(http_request, current_user)

    try:
        budget_context = current_user.runtime_budget_context
        if budget_context is None:
            raise ApiError(503, ErrorCode.GOAL_BUDGET_CONTEXT_UNAVAILABLE, "Goal budget context is unavailable.")
        metadata: dict[str, object] = {GOAL_BUDGET_CONTEXT_METADATA_KEY: goal_budget_context_payload(budget_context)}
        knowledge_base_scope = get_knowledge_base_scope()
        if knowledge_base_scope is not None:
            metadata[GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY] = goal_knowledge_base_scope_payload(knowledge_base_scope)
        snapshot = await GoalService.create_goal(
            payload.to_goal_create(
                conversation_id=conversation_id,
                created_by_user_id=current_user.user_id,
                metadata=metadata,
            )
        )
    except ActiveGoalConflictError as exc:
        raise ApiError(409, ErrorCode.GOAL_ALREADY_ACTIVE, str(exc)) from exc
    except GoalDeadlineNotFutureError as exc:
        raise RequestValidationError(
            [{"type": "value_error", "loc": ("body", "deadline_at"), "msg": f"Value error, {exc}"}]
        ) from exc
    except GoalServiceError as exc:
        raise ApiError(400, ErrorCode.GOAL_REQUEST_INVALID, str(exc)) from exc

    if eval_environment is None:
        fire_and_forget(
            generate_title_background(conversation_id, _goal_title_seed(snapshot), budget_context=budget_context),
            description="generate conversation title",
            on_error=log_title_generation_error(conversation_id),
        )

    try:
        model_policy_overlay = capture_runtime_model_policy_overlay(current_user)
        if eval_environment is None:
            await create_and_enqueue_goal_start_follow_up(
                snapshot=snapshot,
                user_id=current_user.user_id,
                agent_id=conversation.agent_id,
                model_policy_overlay=model_policy_overlay,
                budget_context=budget_context,
            )
        else:
            run = await create_goal_start_follow_up_run(
                snapshot=snapshot,
                user_id=current_user.user_id,
                agent_id=conversation.agent_id,
            )
            if run.root_call_id is None:
                raise RuntimeError("Goal start driver run is missing its root call id.")
            with (
                eval_environment_scope(eval_environment),
                runtime_model_policy_overlay_scope(model_policy_overlay, principal=current_user),
            ):
                result = await run_goal_start_follow_up(
                    snapshot,
                    conversation_run_id=run.id,
                    root_call_id=run.root_call_id,
                )
            if result is None:
                raise RuntimeError("Goal start driver did not return durable goal state.")
            snapshot = result
    except Exception as exc:  # noqa: BLE001 - goal already exists; surface the failed automation in goal state.
        logger.error(
            "Goal start follow-up failed",
            event="goal_start_follow_up_enqueue_failed",
            data={"conversation_id": conversation_id, "goal_id": snapshot.goal.id, "error_type": type(exc).__name__},
            exc_info=True,
        )
        failure_snapshot = await record_goal_start_follow_up_failure(
            snapshot,
            {"error_type": type(exc).__name__, "error_message": str(exc)},
        )
        if failure_snapshot is not None:
            snapshot = failure_snapshot
        if eval_environment is not None:
            raise

    return await goal_overview_for_snapshot(
        conversation_id=conversation_id,
        snapshot=snapshot,
        user_id=current_user.user_id,
    )


@router.get("/{conversation_id}/goal", response_model=GoalOverviewResponse)
async def get_conversation_goal_overview(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> GoalOverviewResponse:
    """Get the latest goal overview for the conversation side panel."""
    _require_goal_feature_tenant(current_user)
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
    )

    conversation = await ConversationService.get_conversation(conversation_id)
    if not conversation:
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, f"Conversation {conversation_id} not found")

    snapshot = await GoalService.get_latest_conversation_goal(conversation_id)
    return await goal_overview_for_snapshot(
        conversation_id=conversation_id,
        user_id=current_user.user_id,
        snapshot=snapshot,
    )


@router.get("/{conversation_id}/goal/events", response_model=GoalEventsResponse)
async def get_conversation_goal_events(
    conversation_id: str = Path(..., description="The conversation ID"),
    before_sequence: int | None = Query(
        None,
        ge=1,
        le=9_223_372_036_854_775_807,
        description="Return events before this sequence",
    ),
    limit: int = Query(50, ge=1, le=100, description="Number of goal events to return"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> GoalEventsResponse:
    """Page through events for the latest visible conversation goal."""
    _require_goal_feature_tenant(current_user)
    await require_conversation_access(conversation_id, current_user.user_id)

    snapshot = await GoalService.get_latest_conversation_goal(conversation_id)
    if snapshot is None:
        raise ApiError(404, ErrorCode.GOAL_NOT_FOUND, f"Conversation {conversation_id} has no goal")

    events = await GoalService.list_recent_events(
        snapshot.goal.id,
        before_sequence=before_sequence,
        limit=limit + 1,
    )
    has_more = len(events) > limit
    page_events = events[-limit:]
    next_status_event = (
        await GoalService.get_next_status_event(
            snapshot.goal.id,
            after_sequence=page_events[-1].sequence,
        )
        if before_sequence is not None and page_events
        else None
    )
    return GoalEventsResponse(
        goal_id=snapshot.goal.id,
        events=list(
            reversed(
                goal_event_responses(
                    snapshot,
                    page_events,
                    next_status_event=next_status_event,
                )
            )
        ),
        has_more=has_more,
    )


@router.patch("/{conversation_id}/goal", response_model=GoalOverviewResponse)
async def update_conversation_goal(
    payload: GoalUpdateRequest,
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = ConversationWriter,
) -> GoalOverviewResponse:
    """Update objective, deadline, or operating boundaries for the latest visible goal."""
    _require_goal_feature_tenant(current_user)
    conversation = await _require_conversation_mutation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="editor",
    )
    if conversation is None:
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, f"Conversation {conversation_id} not found")

    snapshot = await GoalService.get_latest_conversation_goal(conversation_id)
    if snapshot is None:
        raise ApiError(404, ErrorCode.GOAL_NOT_FOUND, f"Conversation {conversation_id} has no goal")
    try:
        snapshot = await GoalService.update_goal_details(
            snapshot.goal.id,
            payload.to_goal_details_update(actor_id=current_user.user_id),
        )
    except GoalNotFoundError as exc:
        raise ApiError(404, ErrorCode.GOAL_NOT_FOUND, str(exc)) from exc
    except GoalVersionConflictError as exc:
        raise ApiError(409, ErrorCode.GOAL_VERSION_CONFLICT, str(exc)) from exc
    except GoalDeadlineNotFutureError as exc:
        raise RequestValidationError(
            [{"type": "value_error", "loc": ("body", "deadline_at"), "msg": f"Value error, {exc}"}]
        ) from exc
    except GoalServiceError as exc:
        raise ApiError(400, ErrorCode.GOAL_REQUEST_INVALID, str(exc)) from exc

    return await goal_overview_for_snapshot(
        conversation_id=conversation_id,
        user_id=current_user.user_id,
        snapshot=snapshot,
    )


@router.post("/{conversation_id}/goal/pause", response_model=GoalOverviewResponse)
async def pause_conversation_goal(
    payload: GoalActionRequest | None = Body(default=None),
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = ConversationWriter,
) -> GoalOverviewResponse:
    """Pause the current visible goal so it stops steering future agent turns."""
    return await _run_conversation_goal_action(
        conversation_id=conversation_id,
        current_user=current_user,
        payload=payload,
        action=GoalService.pause_conversation_goal,
    )


@router.post("/{conversation_id}/goal/cancel", response_model=GoalOverviewResponse)
async def cancel_conversation_goal(
    payload: GoalActionRequest | None = Body(default=None),
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = ConversationWriter,
) -> GoalOverviewResponse:
    """Cancel the current open goal."""
    overview = await _run_conversation_goal_action(
        conversation_id=conversation_id,
        current_user=current_user,
        payload=payload,
        action=GoalService.cancel_conversation_goal,
    )
    await cancel_active_runs_for_conversation(
        conversation_id,
        tenant=current_user.tenant_name,
        user_id=current_user.user_id,
        origin_type="goal_progress",
    )
    return overview


@router.post("/{conversation_id}/goal/check-now", response_model=GoalOverviewResponse, status_code=202)
async def check_conversation_goal_now(
    http_request: Request,
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = ConversationWriter,
) -> GoalOverviewResponse:
    """Request an immediate reassessment of the current open goal."""
    current_user = await get_execution_principal(http_request, current_user)
    _require_goal_feature_tenant(current_user)
    conversation = await _require_conversation_mutation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="editor",
    )

    if not conversation:
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, f"Conversation {conversation_id} not found")

    snapshot = await GoalService.get_latest_conversation_goal(conversation_id)
    if snapshot is None or not snapshot.is_open:
        raise ApiError(404, ErrorCode.GOAL_OPEN_NOT_FOUND, f"Conversation {conversation_id} has no open goal")
    if snapshot.goal.status == "paused":
        raise ApiError(409, ErrorCode.GOAL_PAUSED, "Resume the goal first.")
    if snapshot.goal.status == "blocked":
        raise ApiError(409, ErrorCode.GOAL_BLOCKED, "Reply in chat to unblock this goal.")
    budget_context = current_user.runtime_budget_context
    if budget_context is None:
        raise ApiError(503, ErrorCode.GOAL_BUDGET_CONTEXT_UNAVAILABLE, "Goal budget context is unavailable.")

    try:
        await enqueue_goal_check_now(
            snapshot=snapshot,
            user_id=current_user.user_id,
            model_policy_overlay=capture_runtime_model_policy_overlay(current_user),
            budget_context=budget_context,
        )
    except GoalBackgroundRunInFlightError as exc:
        raise ApiError(409, ErrorCode.GOAL_RUN_IN_FLIGHT, "The agent is already working on this goal.") from exc
    except GoalCheckNowAlreadyQueuedError as exc:
        raise ApiError(409, ErrorCode.GOAL_CHECK_ALREADY_QUEUED, str(exc)) from exc

    return await goal_overview_for_snapshot(
        conversation_id=conversation_id,
        snapshot=snapshot,
        user_id=current_user.user_id,
    )


@router.post("/{conversation_id}/goal/resume", response_model=GoalOverviewResponse)
async def resume_conversation_goal(
    http_request: Request,
    payload: GoalActionRequest | None = Body(default=None),
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = ConversationWriter,
) -> GoalOverviewResponse:
    """Resume a paused goal and make it active goal context again."""
    current_user = await get_execution_principal(http_request, current_user)

    with runtime_model_policy_overlay_scope(
        capture_runtime_model_policy_overlay(current_user),
        principal=current_user,
    ):
        return await _run_conversation_goal_action(
            conversation_id=conversation_id,
            current_user=current_user,
            payload=payload,
            action=GoalService.resume_conversation_goal,
        )


@router.post("/{conversation_id}/goal/reopen", response_model=GoalOverviewResponse)
async def reopen_conversation_goal(
    http_request: Request,
    payload: GoalActionRequest | None = Body(default=None),
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = ConversationWriter,
) -> GoalOverviewResponse:
    """Reopen the latest terminal goal and make it active goal context again."""
    current_user = await get_execution_principal(http_request, current_user)

    async def _reopen_action(
        action_conversation_id: str,
        *,
        user_id: str,
        status_message: str | None = None,
    ) -> GoalSnapshot:
        return await GoalService.reopen_conversation_goal(
            action_conversation_id,
            triggered_by_id=user_id,
            run_user_id=user_id,
            status_message=status_message or "Reopened by user.",
        )

    with runtime_model_policy_overlay_scope(
        capture_runtime_model_policy_overlay(current_user),
        principal=current_user,
    ):
        return await _run_conversation_goal_action(
            conversation_id=conversation_id,
            current_user=current_user,
            payload=payload,
            action=_reopen_action,
        )


@router.post("/{conversation_id}/goal/archive", response_model=GoalOverviewResponse)
async def archive_conversation_goal(
    payload: GoalActionRequest | None = Body(default=None),
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = ConversationWriter,
) -> GoalOverviewResponse:
    """Archive the latest visible goal and clear active goal mode for the conversation."""
    return await _run_conversation_goal_action(
        conversation_id=conversation_id,
        current_user=current_user,
        payload=payload,
        action=GoalService.archive_conversation_goal,
    )


def _goal_title_seed(snapshot: GoalSnapshot) -> str:
    criteria = sorted(
        snapshot.criteria,
        key=lambda criterion: (criterion.ordinal is None, criterion.ordinal or 0, criterion.id),
    )
    lines = [snapshot.goal.objective]
    if criteria:
        lines.extend(["", "Success criteria:", *[f"- {criterion.title}" for criterion in criteria]])
    return "\n".join(lines)
