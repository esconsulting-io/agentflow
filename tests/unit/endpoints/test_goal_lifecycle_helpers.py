from types import SimpleNamespace

from app.endpoints.execution import _goal_lifecycle_metadata_delta, _goal_lifecycle_response_payload
from framework.execution.goal_mode import GoalCriterionProgress, GoalProgress


def test_goal_lifecycle_complete_preserves_completed_goal_context() -> None:
    progress = GoalProgress(
        status="completed",
        criteria=(GoalCriterionProgress(criterion_index=1, status="completed"),),
        completed_count=1,
        total_count=1,
    )
    progress_payload = progress.model_dump(mode="json", exclude_none=True)
    conversation = SimpleNamespace(
        metadata={
            "active_goal": {
                "version": 1,
                "status": "completed",
                "source": "slash_command",
                "objective": "Ship customer export",
                "acceptance_criteria": ["Export exists"],
                "progress": progress_payload,
            }
        }
    )

    assert _goal_lifecycle_metadata_delta(conversation, "complete") == {
        "active_goal": {
            "version": 1,
            "status": "completed",
            "source": "slash_command",
            "objective": "Ship customer export",
            "acceptance_criteria": ["Export exists"],
            "progress": progress_payload,
        }
    }


def test_goal_lifecycle_response_payload_exposes_single_active_goal_object() -> None:
    metadata_delta = {
        "active_goal": {
            "version": 1,
            "status": "cleared",
            "source": "slash_command",
        }
    }

    response = _goal_lifecycle_response_payload(
        conversation_id="conv-goal",
        message_id="msg-goal",
        metadata_delta=metadata_delta,
    )

    assert response["active_goal"] == metadata_delta["active_goal"]
    assert "active_goal" not in response["active_goal"]
    assert response["success"] is True
