"""Internal goal progress tracking tool."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Annotated, Any, cast

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from framework import tool
from framework.exceptions import ToolError
from framework.execution.goal_mode import (
    GoalCriterionProgress,
    GoalProgress,
    GoalProgressStatus,
    GoalState,
)
from framework.services.conversation_service import ConversationService
from framework.utils.datetime_utils import utc_now_aware

MAX_GOAL_PROGRESS_UPDATES = 20


class GoalCriterionProgressUpdate(BaseModel):
    """A status update for one acceptance criterion by one-based index."""

    model_config = ConfigDict(extra="forbid")

    criterion_index: Annotated[int, Field(strict=True, ge=1)]
    status: GoalProgressStatus


GoalProgressUpdates = Annotated[
    list[GoalCriterionProgressUpdate],
    Field(max_length=MAX_GOAL_PROGRESS_UPDATES),
]
_GOAL_PROGRESS_UPDATES_ADAPTER = TypeAdapter(GoalProgressUpdates)
_GOAL_PROGRESS_STATUSES: set[GoalProgressStatus] = {"pending", "in_progress", "completed", "blocked"}


def _validate_updates(raw_updates: Any) -> list[GoalCriterionProgressUpdate]:
    if raw_updates is None:
        return []
    if not isinstance(raw_updates, list):
        raise ToolError(tool_name="update_goal_progress", message="criteria_updates must be a list")
    if not raw_updates:
        return []
    if len(raw_updates) > MAX_GOAL_PROGRESS_UPDATES:
        raise ToolError(
            tool_name="update_goal_progress",
            message=f"criteria_updates cannot include more than {MAX_GOAL_PROGRESS_UPDATES} items",
        )
    try:
        updates = _GOAL_PROGRESS_UPDATES_ADAPTER.validate_python(raw_updates)
    except ValidationError as exc:
        first_error = exc.errors()[0]["msg"] if exc.errors() else str(exc)
        raise ToolError(
            tool_name="update_goal_progress",
            message=f"criteria_updates payload is invalid: {first_error}",
        ) from exc
    seen_indexes: set[int] = set()
    for update in updates:
        if update.criterion_index in seen_indexes:
            raise ToolError(
                tool_name="update_goal_progress",
                message=f"criterion_index {update.criterion_index} cannot be updated more than once",
            )
        seen_indexes.add(update.criterion_index)
    return updates


def _validate_status(status: Any) -> GoalProgressStatus | None:
    if status is None:
        return None
    if not isinstance(status, str):
        raise ToolError(
            tool_name="update_goal_progress",
            message="status must be one of: pending, in_progress, completed, blocked",
        )
    if status not in _GOAL_PROGRESS_STATUSES:
        raise ToolError(
            tool_name="update_goal_progress",
            message="status must be one of: pending, in_progress, completed, blocked",
        )
    return cast(GoalProgressStatus, status)


def _initial_criteria_statuses(progress: GoalProgress | None, total_count: int) -> dict[int, GoalProgressStatus]:
    statuses: dict[int, GoalProgressStatus] = dict.fromkeys(range(1, total_count + 1), "pending")
    if progress is None:
        return statuses
    for item in progress.criteria:
        if 1 <= item.criterion_index <= total_count:
            statuses[item.criterion_index] = item.status
    return statuses


def _infer_goal_status(statuses: dict[int, GoalProgressStatus]) -> GoalProgressStatus:
    if not statuses:
        return "pending"
    values = set(statuses.values())
    if values == {"completed"}:
        return "completed"
    if "blocked" in values:
        return "blocked"
    if values & {"completed", "in_progress"}:
        return "in_progress"
    return "pending"


def _validate_goal_status_override(
    status: GoalProgressStatus | None,
    *,
    completed_count: int,
    total_count: int,
    has_non_pending_criteria: bool,
) -> GoalProgressStatus | None:
    if status == "completed" and completed_count < total_count:
        raise ToolError(
            tool_name="update_goal_progress",
            message="status cannot be completed until all acceptance criteria are completed",
        )
    if status == "pending" and has_non_pending_criteria:
        raise ToolError(
            tool_name="update_goal_progress",
            message="status cannot be pending when any acceptance criterion has progress",
        )
    return status


def _progress_payload(progress: GoalProgress) -> dict[str, Any]:
    return {
        "version": progress.version,
        "status": progress.status,
        "completed_count": progress.completed_count,
        "total_count": progress.total_count,
        "updated_at": progress.updated_at,
        "criteria": [
            {
                "criterion_index": item.criterion_index,
                "status": item.status,
            }
            for item in progress.criteria
        ],
    }


@tool(
    agent=["MainAgent"],
    name="update_goal_progress",
    label="Update Goal Progress",
    tags=["goal", "progress"],
    group="Goal Management",
    icon="check_circle",
    description=(
        "Update the active /goal progress by one-based acceptance-criteria indexes. "
        "Use this after completing, starting, or blocking a criterion."
    ),
    show_in_timeline=False,
    show_in_panel=False,
)
async def update_goal_progress(
    criteria_updates: GoalProgressUpdates | None = None,
    status: GoalProgressStatus | None = None,
    **kwargs: Any,
) -> AsyncGenerator[Any, None]:
    """Persist sanitized progress for the active goal in this conversation."""

    validated_updates = _validate_updates(criteria_updates)
    validated_status = _validate_status(status)
    if not validated_updates and validated_status is None:
        raise ToolError(
            tool_name="update_goal_progress",
            message="Provide at least one criteria update or a goal status.",
        )

    conversation_id = kwargs.get("conversation_id")
    if not conversation_id:
        raise ToolError(tool_name="update_goal_progress", message="update_goal_progress requires conversation_id")

    conversation = await ConversationService.get_conversation(conversation_id)
    if conversation is None:
        raise ToolError(tool_name="update_goal_progress", message=f"Conversation {conversation_id} not found")

    state = GoalState.from_metadata(getattr(conversation, "metadata", None))
    if state is None or state.status != "active":
        raise ToolError(tool_name="update_goal_progress", message="No active goal is available for this conversation")

    total_count = len(state.acceptance_criteria)
    if validated_updates and total_count == 0:
        raise ToolError(
            tool_name="update_goal_progress",
            message="Cannot update acceptance-criteria progress because the active goal has no criteria",
        )

    statuses = _initial_criteria_statuses(state.progress, total_count)
    for update in validated_updates:
        if update.criterion_index > total_count:
            raise ToolError(
                tool_name="update_goal_progress",
                message=f"criterion_index {update.criterion_index} exceeds the {total_count} acceptance criteria",
            )
        statuses[update.criterion_index] = update.status

    completed_count = sum(1 for item in statuses.values() if item == "completed")
    has_non_pending_criteria = any(item != "pending" for item in statuses.values())
    goal_status = _validate_goal_status_override(
        validated_status,
        completed_count=completed_count,
        total_count=total_count,
        has_non_pending_criteria=has_non_pending_criteria,
    ) or _infer_goal_status(statuses)

    updated_at = utc_now_aware().replace(microsecond=0).isoformat().replace("+00:00", "Z")
    criteria_progress = tuple(
        GoalCriterionProgress(criterion_index=index, status=statuses[index]) for index in range(1, total_count + 1)
    )
    progress = GoalProgress(
        status=goal_status,
        criteria=criteria_progress,
        completed_count=completed_count,
        total_count=total_count,
        updated_at=updated_at,
    )
    updated_state = state.model_copy(update={"progress": progress})

    await ConversationService.update_conversation(conversation_id, metadata=updated_state.to_metadata_delta())

    yield _progress_payload(progress)
