"""Goal lifecycle values shared by the storage constraints and request models."""

from typing import Literal, TypeAlias, get_args

GoalRunStatus: TypeAlias = Literal["in_progress", "waiting", "blocked", "paused", "completed", "cancelled"]
GoalCriterionStatus: TypeAlias = Literal["pending", "in_progress", "satisfied", "failed", "skipped"]
GoalContinuationStatus: TypeAlias = Literal["active", "completed", "cancelled", "failed"]
GoalContinuationWaitKind: TypeAlias = Literal["delay", "wait_until", "wait_for_any", "system_recheck"]
GoalEventType: TypeAlias = Literal[
    "created",
    "checkpointed",
    "paused",
    "resumed",
    "reopened",
    "archived",
    "criteria_updated",
    "details_updated",
    "journal_updated",
    "continuation_started",
    "continuation_closed",
    "continuation_requested",
    "continuation_ignored",
    "drift_flagged",
]
GoalActorType: TypeAlias = Literal["user", "agent", "system", "workflow"]
GoalCheckpointOutcome: TypeAlias = Literal["continue", "ask_user", "wait", "block", "complete", "cancel"]
GoalAttentionMarkerKind: TypeAlias = Literal["needs_approval", "needs_reply", "needs_review"]
GoalEvidenceSourceType: TypeAlias = Literal[
    "conversation_part",
    "tool_result",
    "workflow_event",
    "external_system",
    "user_confirmation",
    "system_check",
]

GOAL_ACTIVE_STATUS_VALUES = ("in_progress", "waiting", "blocked")
GOAL_OPEN_STATUS_VALUES = (*GOAL_ACTIVE_STATUS_VALUES, "paused")
GOAL_TERMINAL_STATUS_VALUES = ("completed", "cancelled")
GOAL_STATUS_VALUES = (*GOAL_OPEN_STATUS_VALUES, *GOAL_TERMINAL_STATUS_VALUES)
GOAL_ACTOR_TYPE_VALUES = get_args(GoalActorType)
GOAL_CHECKPOINT_OUTCOME_VALUES = get_args(GoalCheckpointOutcome)
GOAL_CRITERION_STATUS_VALUES = get_args(GoalCriterionStatus)
GOAL_EVENT_TYPE_VALUES = get_args(GoalEventType)
GOAL_ACTIVE_CONTINUATION_STATUS_VALUES = ("active",)
