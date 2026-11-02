"""Goal workflow tools."""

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
        "create_artifact_for_review",
        "wait_for_artifact_response",
        "search_workflow_events",
    }
)

__all__ = ["GOAL_STATE_TOOL_NAMES"]
