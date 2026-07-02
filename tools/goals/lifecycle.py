"""Agent-facing goal lifecycle tools."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from framework.context.tool_context import get_tenant_id
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.goals.feature_policy import GoalFeatureDisabledError, require_goal_feature_enabled
from framework.goals.models import (
    CRITERION_TITLE_MAX_CHARS,
    OBJECTIVE_MAX_CHARS,
    SUMMARY_MAX_CHARS,
    GoalCreate,
    GoalCriterionDraft,
    GoalCriterionStatus,
    GoalCriterionUpdate,
    GoalEvidence,
)
from framework.services.goal_service import ActiveGoalConflictError, GoalNotFoundError, GoalService, GoalServiceError

ObjectiveInput = Annotated[str, Field(min_length=1, max_length=OBJECTIVE_MAX_CHARS)]
SummaryInput = Annotated[str, Field(min_length=1, max_length=SUMMARY_MAX_CHARS)]
CriterionTitleInput = Annotated[str, Field(min_length=1, max_length=CRITERION_TITLE_MAX_CHARS)]


class GoalCriterionLifecycleUpdate(BaseModel):
    """One existing criterion update requested by the agent."""

    model_config = ConfigDict(extra="forbid")

    criterion_id: str = Field(min_length=1, max_length=255)
    status: GoalCriterionStatus | None = None
    note: str | None = Field(default=None, min_length=1, max_length=SUMMARY_MAX_CHARS)
    evidence_summary: str | None = Field(default=None, min_length=1, max_length=SUMMARY_MAX_CHARS)


def _tool_error(tool_name: str, message: str) -> ToolError:
    return ToolError(message, tool_name=tool_name, is_retryable=False, error_type="VALIDATION_ERROR")


def _runtime_id(value: Any, field_name: str, tool_name: str) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise _tool_error(tool_name, f"{field_name} is required")
    return value


def _require_goal_feature(tool_name: str) -> None:
    try:
        require_goal_feature_enabled(get_tenant_id())
    except GoalFeatureDisabledError as exc:
        raise _tool_error(tool_name, str(exc)) from exc


def _criterion_drafts(values: list[str] | None, *, tool_name: str) -> list[GoalCriterionDraft]:
    if not values:
        return []
    if len(values) > 50:
        raise _tool_error(tool_name, "criteria cannot include more than 50 items")
    try:
        return [GoalCriterionDraft(title=value) for value in values]
    except ValueError as exc:
        raise _tool_error(tool_name, str(exc)) from exc


def _evidence(summary: str, *, source_id: str) -> GoalEvidence:
    return GoalEvidence(source_type="conversation_part", source_id=source_id, summary=summary)


def _criterion_updates(
    values: list[GoalCriterionLifecycleUpdate] | None,
    *,
    tool_name: str,
    source_id: str,
) -> list[GoalCriterionUpdate]:
    if not values:
        return []
    if len(values) > 50:
        raise _tool_error(tool_name, "criterion updates cannot include more than 50 items")
    updates: list[GoalCriterionUpdate] = []
    for item in values:
        evidence = [_evidence(item.evidence_summary, source_id=source_id)] if item.evidence_summary else []
        try:
            updates.append(
                GoalCriterionUpdate(
                    criterion_id=item.criterion_id,
                    status=item.status,
                    note=item.note,
                    evidence=evidence,
                )
            )
        except ValueError as exc:
            raise _tool_error(tool_name, str(exc)) from exc
    return updates


def _snapshot_response(snapshot: Any) -> dict[str, Any]:
    return {
        "goal_id": snapshot.goal.id,
        "conversation_id": snapshot.goal.conversation_id,
        "status": snapshot.goal.status,
        "version": snapshot.goal.version,
        "objective": snapshot.goal.objective,
        "criteria_count": len(snapshot.criteria),
    }


@tool(
    name="start_goal",
    agent=["MainAgent"],
    label="Start Goal",
    description="Create and activate a durable goal for this conversation when the user asks to track ongoing work.",
    tags=["goal", "lifecycle"],
    group="Goals",
    icon="agentic-playbook",
    progress_updates=(("goal_starting", "Starting a goal..."),),
)
async def start_goal(
    objective: ObjectiveInput,
    criteria: list[CriterionTitleInput] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Start a conversation goal from inside the agent turn."""
    tool_name = "start_goal"
    conversation_id = _runtime_id(kwargs.get("conversation_id"), "conversation_id", tool_name)
    user_id = _runtime_id(kwargs.get("user_id"), "user_id", tool_name)
    call_id = _runtime_id(kwargs.get("call_id"), "call_id", tool_name)
    _require_goal_feature(tool_name)
    try:
        snapshot = await GoalService.create_goal(
            GoalCreate(
                conversation_id=conversation_id,
                objective=objective,
                created_by_user_id=user_id,
                criteria=_criterion_drafts(criteria, tool_name=tool_name),
                metadata={"created_by": "agent_tool", "tool_call_id": call_id},
            )
        )
    except ActiveGoalConflictError as exc:
        raise _tool_error(tool_name, str(exc)) from exc
    except GoalServiceError as exc:
        raise _tool_error(tool_name, str(exc)) from exc
    return {"result": "created", "follow_up_status": "current_turn", **_snapshot_response(snapshot)}


@tool(
    name="update_goal_criteria",
    agent=["MainAgent"],
    label="Update Goal Criteria",
    description="Add new criteria or retire/update existing criteria for the active goal.",
    tags=["goal", "criteria"],
    group="Goals",
    icon="agentic-playbook",
    runtime_visibility="goal_mode",
    progress_updates=(("goal_criteria_updating", "Updating goal criteria..."),),
)
async def update_goal_criteria(
    summary: SummaryInput,
    added_criteria: list[CriterionTitleInput] | None = None,
    updates: list[GoalCriterionLifecycleUpdate] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Evolve acceptance criteria for the active goal."""
    tool_name = "update_goal_criteria"
    conversation_id = _runtime_id(kwargs.get("conversation_id"), "conversation_id", tool_name)
    call_id = _runtime_id(kwargs.get("call_id"), "call_id", tool_name)
    _require_goal_feature(tool_name)
    message_id = kwargs.get("message_id")
    source_id = call_id if message_id is None else _runtime_id(message_id, "message_id", tool_name)
    snapshot = await GoalService.get_active_goal(conversation_id)
    if snapshot is None:
        raise _tool_error(tool_name, "update_goal_criteria requires an active goal in this conversation")
    try:
        updated = await GoalService.update_goal_criteria(
            snapshot.goal.id,
            expected_version=snapshot.goal.version,
            triggered_by_id=call_id,
            summary=summary,
            added_criteria=_criterion_drafts(added_criteria, tool_name=tool_name),
            criterion_updates=_criterion_updates(updates, tool_name=tool_name, source_id=source_id),
            idempotency_key=f"goal_criteria_update:{snapshot.goal.id}:{call_id}",
        )
    except (GoalNotFoundError, GoalServiceError) as exc:
        raise _tool_error(tool_name, str(exc)) from exc
    return {"result": "updated", **_snapshot_response(updated)}


@tool(
    name="reopen_goal",
    agent=["MainAgent"],
    label="Reopen Goal",
    description="Reopen the latest completed or cancelled goal when new evidence shows the work is active again.",
    tags=["goal", "lifecycle"],
    group="Goals",
    icon="agentic-playbook",
    progress_updates=(("goal_reopening", "Reopening the goal..."),),
)
async def reopen_goal(
    reason: SummaryInput,
    evidence_summary: SummaryInput,
    **kwargs: Any,
) -> dict[str, Any]:
    """Reopen the latest terminal goal in this conversation."""
    tool_name = "reopen_goal"
    conversation_id = _runtime_id(kwargs.get("conversation_id"), "conversation_id", tool_name)
    user_id = _runtime_id(kwargs.get("user_id"), "user_id", tool_name)
    call_id = _runtime_id(kwargs.get("call_id"), "call_id", tool_name)
    _require_goal_feature(tool_name)
    try:
        snapshot = await GoalService.reopen_conversation_goal(
            conversation_id,
            triggered_by_id=call_id,
            status_message=reason,
            evidence=[_evidence(evidence_summary, source_id=call_id)],
            triggered_by_type="agent",
        )
    except (GoalNotFoundError, GoalServiceError) as exc:
        raise _tool_error(tool_name, str(exc)) from exc
    return {"result": "reopened", "requested_by_user_id": user_id, **_snapshot_response(snapshot)}
