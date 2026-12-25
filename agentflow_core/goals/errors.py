"""Errors raised by the goal service and its store."""

from __future__ import annotations


class GoalServiceError(ValueError):
    """Base class for goal service errors."""


class GoalDeadlineNotFutureError(GoalServiceError):
    """The proposed due date has passed according to the owning database."""

    def __init__(self) -> None:
        super().__init__("deadline_at must be in the future")


class GoalContinuationFollowUpEnqueueError(RuntimeError):
    """Raised when a continuation callback cannot queue its follow-up job."""


class GoalNotFoundError(LookupError):
    """Raised when a goal id does not exist."""


class ActiveGoalConflictError(GoalServiceError):
    """Raised when a conversation already has an open goal."""


class GoalVersionConflictError(GoalServiceError):
    """Raised when a checkpoint expected a stale goal version."""

    def __init__(self, goal_id: str, expected_version: int, current_version: int) -> None:
        self.goal_id = goal_id
        self.expected_version = expected_version
        self.current_version = current_version
        super().__init__(
            f"Goal {goal_id} version conflict: expected {expected_version}, current version is {current_version}"
        )


class GoalAttentionEpisodeConflictError(GoalServiceError):
    """Raised when a reminder targets an attention episode that is no longer active."""
