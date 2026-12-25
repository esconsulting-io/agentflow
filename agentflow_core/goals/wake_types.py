"""Wake reasons and the pure continuation wake classifier shared by goal_service and goal_wake."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Mapping

from agentflow_core.database.goal_vocabulary import GOAL_ACTIVE_CONTINUATION_STATUS_VALUES, GoalEventType
from agentflow_core.goals.models import GOAL_ACTIVE_STATUSES, GoalContinuationData, GoalContinuationRequest, GoalRunData


class WakeReason(StrEnum):
    TIMER_FIRED = "timer_fired"
    EVENT_FIRED = "event_fired"
    WAIT_STALE = "wait_stale"
    DEADLINE_OVERDUE = "deadline_overdue"
    ORPHANED_WAIT = "orphaned_wait"
    USER_CHECK_NOW = "user_check_now"
    SYSTEM_RECHECK = "system_recheck"


CONTINUATION_WAKE_REASONS = frozenset(
    {
        WakeReason.TIMER_FIRED,
        WakeReason.EVENT_FIRED,
        WakeReason.WAIT_STALE,
        WakeReason.SYSTEM_RECHECK,
    }
)
PROGRESS_WAKE_REASONS = frozenset(
    {
        WakeReason.DEADLINE_OVERDUE,
        WakeReason.ORPHANED_WAIT,
        WakeReason.USER_CHECK_NOW,
    }
)


def continuation_wake_event_type(
    *,
    goal: GoalRunData,
    continuation: GoalContinuationData,
    payload: GoalContinuationRequest,
    reason: WakeReason,
    feature_enabled: bool,
) -> tuple[GoalEventType, str | None]:
    if not feature_enabled:
        return "continuation_ignored", "feature_disabled"
    if goal.archived_at is not None:
        return "continuation_ignored", "goal_is_archived"
    if goal.status == "paused":
        return "continuation_ignored", "goal_is_paused"
    if goal.status not in GOAL_ACTIVE_STATUSES:
        return "continuation_ignored", "goal_is_terminal"
    if continuation.status not in GOAL_ACTIVE_CONTINUATION_STATUS_VALUES:
        return "continuation_ignored", "continuation_is_closed"
    if reason is not WakeReason.EVENT_FIRED:
        if payload.actor_type != "system" or payload.actor_id is None:
            return "continuation_ignored", "system_identity_missing"
        return "continuation_requested", None
    if continuation.workflow_id is not None:
        callback_workflow_id = _nested_string(payload.metadata, "workflow", "journeyUuid")
        if callback_workflow_id is not None and callback_workflow_id != continuation.workflow_id:
            return "continuation_ignored", "workflow_mismatch"
        if continuation.workflow_run_id is None:
            return "continuation_ignored", "workflow_run_missing"
    if continuation.workflow_run_id is not None:
        callback_run_id = payload.actor_id or _nested_string(payload.metadata, "workflow", "instanceUuid")
        if callback_run_id != continuation.workflow_run_id:
            return "continuation_ignored", "workflow_run_mismatch"
    return "continuation_requested", None


def _nested_string(payload: Mapping[str, Any], parent_key: str, child_key: str) -> str | None:
    parent = payload.get(parent_key)
    if not isinstance(parent, Mapping):
        return None
    value = parent.get(child_key)
    return value if isinstance(value, str) and value else None


__all__ = [
    "CONTINUATION_WAKE_REASONS",
    "PROGRESS_WAKE_REASONS",
    "WakeReason",
    "continuation_wake_event_type",
]
