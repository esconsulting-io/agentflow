"""Goal-mode domain contracts."""

from agentflow_core.database.goal_vocabulary import (
    GOAL_ACTOR_TYPE_VALUES,
    GOAL_CHECKPOINT_OUTCOME_VALUES,
    GOAL_CRITERION_STATUS_VALUES,
    GOAL_EVENT_TYPE_VALUES,
    GOAL_OPEN_STATUS_VALUES,
    GOAL_STATUS_VALUES,
    GOAL_TERMINAL_STATUS_VALUES,
    GoalCheckpointOutcome,
)
from agentflow_core.goals.models import (
    GOAL_OPEN_STATUSES,
    GOAL_TERMINAL_STATUSES,
    GoalCheckpoint,
    GoalContinuationRequest,
    GoalCreate,
    GoalCriterionData,
    GoalCriterionDraft,
    GoalCriterionUpdate,
    GoalEventData,
    GoalEvidence,
    GoalRunData,
    GoalSnapshot,
    goal_status_for_checkpoint,
)

# The skill an active goal run always includes; the goal feature owns it.
GOAL_SKILL_NAME = "goal-management"

GOAL_STATE_TOOL_NAMES = frozenset(
    {
        "start_goal",
        "update_goal",
        "update_goal_criteria",
        "update_goal_journal",
        "checkpoint_goal",
        "complete_goal",
        "cancel_wait",
        "reopen_goal",
        "delay",
        "wait_until",
        "wait_for_any",
        "wait_for_artifact_response",
    }
)

__all__ = [
    "GOAL_SKILL_NAME",
    "GOAL_STATE_TOOL_NAMES",
    "GOAL_ACTOR_TYPE_VALUES",
    "GOAL_CHECKPOINT_OUTCOME_VALUES",
    "GOAL_CRITERION_STATUS_VALUES",
    "GOAL_EVENT_TYPE_VALUES",
    "GOAL_OPEN_STATUSES",
    "GOAL_OPEN_STATUS_VALUES",
    "GOAL_STATUS_VALUES",
    "GOAL_TERMINAL_STATUSES",
    "GOAL_TERMINAL_STATUS_VALUES",
    "GoalCheckpoint",
    "GoalCheckpointOutcome",
    "GoalContinuationRequest",
    "GoalCreate",
    "GoalCriterionData",
    "GoalCriterionDraft",
    "GoalCriterionUpdate",
    "GoalEventData",
    "GoalEvidence",
    "GoalRunData",
    "GoalSnapshot",
    "goal_status_for_checkpoint",
]
