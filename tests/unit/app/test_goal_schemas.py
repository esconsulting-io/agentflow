from __future__ import annotations

from datetime import datetime, timedelta

from pydantic import ValidationError
import pytest

from app.schemas.goals import (
    GoalActionRequest,
    GoalContinuationCallbackRequest,
    GoalStartRequest,
    goal_overview_response,
)
from framework.goals.models import GoalContinuationData, GoalEventData, GoalRunData, GoalSnapshot

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _now() -> datetime:
    return datetime(2026, 6, 18, 12, 0, 0)


def _snapshot() -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Book the meeting",
            status="in_progress",
            version=1,
            created_at=_now(),
            updated_at=_now(),
        )
    )


def _event(payload: dict[str, object]) -> GoalEventData:
    return GoalEventData(
        id="gevt_1",
        goal_id="goal_1",
        conversation_id="conv_1",
        sequence=1,
        event_type="checkpointed",
        actor_type="agent",
        from_status="in_progress",
        to_status="in_progress",
        from_version=1,
        to_version=2,
        payload=payload,
        created_at=_now(),
    )


def _continuation(status: str = "active") -> GoalContinuationData:
    return GoalContinuationData(
        id="gcont_1",
        goal_id="goal_1",
        conversation_id="conv_1",
        goal_version=1,
        status=status,
        summary="Waiting for Contact A to reply",
        created_at=_now(),
        updated_at=_now(),
    )


def test_goal_overview_timeline_allows_non_checkpoint_events_without_checkpoint_fields() -> None:
    created_event = _event({}).model_copy(update={"event_type": "created"})

    response = goal_overview_response(conversation_id="conv_1", snapshot=_snapshot(), events=[created_event])

    timeline_item = response.timeline[0]
    assert timeline_item.outcome is None
    assert timeline_item.summary is None
    assert timeline_item.status_message is None


def test_goal_overview_timeline_rejects_invalid_checkpoint_payload_enum() -> None:
    event = _event({"outcome": "made_up"})

    with pytest.raises(ValueError, match="payload.outcome is invalid"):
        goal_overview_response(conversation_id="conv_1", snapshot=_snapshot(), events=[event])


def test_goal_overview_includes_continuations_without_workflow_plumbing() -> None:
    response = goal_overview_response(
        conversation_id="conv_1",
        snapshot=_snapshot(),
        continuations=[_continuation()],
    )

    continuation = response.continuations[0]
    assert continuation.id == "gcont_1"
    assert continuation.status == "active"
    assert continuation.summary == "Waiting for Contact A to reply"
    assert not hasattr(continuation, "workflow_run_id")


def test_goal_overview_marks_archived_goal_and_elapsed_seconds() -> None:
    archived_at = _now() + timedelta(minutes=5)
    snapshot = GoalSnapshot(
        goal=_snapshot().goal.model_copy(
            update={
                "status": "paused",
                "archived_at": archived_at,
            }
        )
    )

    response = goal_overview_response(conversation_id="conv_1", snapshot=snapshot)

    assert response.goal is not None
    assert response.goal.archived_at == archived_at.isoformat()
    assert response.goal.elapsed_seconds == 300
    assert response.goal.is_active is False
    assert response.goal.is_paused is False
    assert response.goal.is_archived is True


def test_goal_start_request_builds_domain_create_payload() -> None:
    request = GoalStartRequest(
        objective="Book a meeting with Contact A at Account 1",
        criteria=[{"title": "Confirm Contact A's availability"}],
    )

    payload = request.to_goal_create(conversation_id="conv_1", created_by_user_id="auth0|user_test")

    assert payload.conversation_id == "conv_1"
    assert payload.created_by_user_id == "auth0|user_test"
    assert payload.objective == "Book a meeting with Contact A at Account 1"
    assert payload.criteria[0].title == "Confirm Contact A's availability"
    assert payload.metadata == {}


def test_goal_start_request_rejects_noncanonical_objective() -> None:
    with pytest.raises(ValidationError, match="objective cannot include leading or trailing whitespace"):
        GoalStartRequest(objective=" Book the meeting")


def test_goal_start_request_rejects_client_controlled_creator() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        GoalStartRequest(objective="Book the meeting", created_by_user_id="auth0|other_user")


def test_goal_start_request_rejects_client_metadata_bags() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        GoalStartRequest(objective="Book the meeting", metadata={"source": "client"})

    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        GoalStartRequest(
            objective="Book the meeting",
            criteria=[{"title": "Confirm availability", "metadata": {"source": "client"}}],
        )


def test_goal_action_request_allows_optional_status_message() -> None:
    assert GoalActionRequest().status_message is None
    assert GoalActionRequest(status_message="Paused by user.").status_message == "Paused by user."

    with pytest.raises(ValidationError, match="status_message"):
        GoalActionRequest(status_message=" Paused by user.")


def test_goal_continuation_callback_request_builds_domain_payload() -> None:
    request = GoalContinuationCallbackRequest(
        actor_id="journey_1",
        summary="Reply webhook received",
        source_event_id="reply_1",
        idempotency_key="reply_1",
        metadata={"mailbox": "sales"},
    )

    payload = request.to_continuation_request()

    assert payload.actor_type == "workflow"
    assert payload.actor_id == "journey_1"
    assert payload.summary == "Reply webhook received"
    assert payload.source_event_id == "reply_1"
    assert payload.idempotency_key == "reply_1"
    assert payload.metadata == {"mailbox": "sales"}


def test_goal_continuation_callback_request_rejects_noncanonical_summary() -> None:
    with pytest.raises(ValidationError, match="summary"):
        GoalContinuationCallbackRequest(idempotency_key="reply_1", summary=" Reply webhook received")


def test_goal_continuation_callback_request_requires_idempotency_key() -> None:
    with pytest.raises(ValidationError, match="idempotency_key"):
        GoalContinuationCallbackRequest()


def test_goal_continuation_callback_request_rejects_client_controlled_actor_type() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        GoalContinuationCallbackRequest(idempotency_key="reply_1", actor_type="agent")


def test_goal_continuation_callback_request_uses_workflow_actor_contract() -> None:
    request = GoalContinuationCallbackRequest(
        actor_id="journey_run_1",
        summary="Contact A replied",
        source_event_id="email_reply_1",
        idempotency_key="email_reply_1",
    )

    payload = request.to_continuation_request()

    assert payload.actor_type == "workflow"
    assert payload.actor_id == "journey_run_1"
