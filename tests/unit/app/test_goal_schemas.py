from __future__ import annotations

from datetime import datetime, timedelta, timezone

from pydantic import ValidationError
import pytest

from agentflow_core.app.schemas.goals import (
    GoalActionRequest,
    GoalContinuationCallbackRequest,
    GoalStartRequest,
    GoalUpdateRequest,
    goal_overview_response,
)
from agentflow_core.database.base import ConversationMarkerData
from agentflow_core.goals.models import (
    GoalContinuationData,
    GoalCriterionData,
    GoalEventData,
    GoalRunData,
    GoalSnapshot,
)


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

    response = goal_overview_response(
        reference_time=_now(),
        conversation_id="conv_1",
        snapshot=_snapshot(),
        timeline_total=1,
        events=[created_event],
    )

    timeline_item = response.timeline[0]
    assert timeline_item.outcome is None
    assert timeline_item.summary is None
    assert timeline_item.status_message is None


def test_goal_overview_serializes_drift_summary_for_the_timeline() -> None:
    drift_event = _event(
        {
            "summary": "The response promised monitoring without an active wait. Persist a durable wait before ending.",
            "findings": [
                {
                    "inconsistency": "No durable wait is armed.",
                    "recommendation": "Persist a durable wait.",
                    "evidence": [],
                }
            ],
        }
    ).model_copy(
        update={
            "event_type": "drift_flagged",
            "actor_type": "system",
            "actor_id": "goal_judge",
            "from_version": 1,
            "to_version": 1,
        }
    )

    response = goal_overview_response(
        reference_time=_now(),
        conversation_id="conv_1",
        snapshot=_snapshot(),
        timeline_total=1,
        events=[drift_event],
    )

    assert response.model_dump(mode="json")["timeline"][0]["summary"] == drift_event.payload["summary"]


def test_goal_overview_timestamps_identify_utc() -> None:
    snapshot = GoalSnapshot(
        goal=_snapshot().goal.model_copy(
            update={
                "status": "completed",
                "deadline_at": _now() + timedelta(hours=1),
                "completed_at": _now() + timedelta(minutes=5),
            }
        ),
        criteria=[
            GoalCriterionData(
                id="criterion_1",
                goal_id="goal_1",
                title="Meeting booked",
                status="satisfied",
                ordinal=0,
                created_at=_now() + timedelta(minutes=1),
                updated_at=_now() + timedelta(minutes=2),
            )
        ],
    )
    continuation = _continuation(status="completed").model_copy(
        update={
            "expected_fire_at": _now() + timedelta(minutes=3),
            "health_check_at": _now() + timedelta(minutes=4),
            "completed_at": _now() + timedelta(minutes=5),
        }
    )
    attention = ConversationMarkerData(
        id="marker_1",
        conversation_id="conv_1",
        kind="needs_review",
        created_at=_now(),
        updated_at=_now() + timedelta(minutes=2),
    )
    response = goal_overview_response(
        reference_time=_now(),
        conversation_id="conv_1",
        snapshot=snapshot,
        timeline_total=1,
        events=[_event({})],
        continuations=[continuation],
        attention_marker=attention,
    )

    assert response.goal is not None
    assert response.goal.created_at == "2026-06-18T12:00:00+00:00"
    assert response.goal.updated_at == "2026-06-18T12:00:00+00:00"
    assert response.goal.deadline_at == "2026-06-18T13:00:00+00:00"
    assert response.goal.completed_at == "2026-06-18T12:05:00+00:00"
    assert response.criteria[0].created_at == "2026-06-18T12:01:00+00:00"
    assert response.criteria[0].updated_at == "2026-06-18T12:02:00+00:00"
    assert response.attention is not None
    assert response.attention.updated_at == "2026-06-18T12:02:00+00:00"
    assert response.timeline[0].created_at == "2026-06-18T12:00:00+00:00"
    assert response.continuations[0].created_at == "2026-06-18T12:00:00+00:00"
    assert response.continuations[0].updated_at == "2026-06-18T12:00:00+00:00"
    assert response.continuations[0].expected_fire_at == "2026-06-18T12:03:00+00:00"
    assert response.continuations[0].health_check_at == "2026-06-18T12:04:00+00:00"
    assert response.continuations[0].completed_at == "2026-06-18T12:05:00+00:00"


@pytest.mark.parametrize(
    ("status", "field_name"),
    [("cancelled", "cancelled_at"), ("failed", "failed_at")],
)
def test_goal_overview_continuation_terminal_timestamps_identify_utc(status: str, field_name: str) -> None:
    continuation = _continuation(status=status).model_copy(update={field_name: _now()})

    response = goal_overview_response(
        reference_time=_now(),
        conversation_id="conv_1",
        snapshot=_snapshot(),
        timeline_total=0,
        continuations=[continuation],
    )

    assert getattr(response.continuations[0], field_name) == "2026-06-18T12:00:00+00:00"


def test_goal_overview_cancelled_timestamp_identifies_utc() -> None:
    snapshot = GoalSnapshot(goal=_snapshot().goal.model_copy(update={"status": "cancelled", "cancelled_at": _now()}))

    response = goal_overview_response(
        reference_time=_now(), conversation_id="conv_1", snapshot=snapshot, timeline_total=0
    )

    assert response.goal is not None
    assert response.goal.cancelled_at == "2026-06-18T12:00:00+00:00"


def test_goal_overview_attention_exposes_episode_start_and_freshness_timestamps() -> None:
    episode_started_at = _now() - timedelta(days=3)
    refreshed_at = _now()
    marker = ConversationMarkerData(
        id="cm_goal_1",
        conversation_id="conv_1",
        kind="needs_review",
        source_type="goal",
        source_id="goal_1",
        created_at=episode_started_at,
        updated_at=refreshed_at,
    )

    response = goal_overview_response(
        reference_time=_now(),
        conversation_id="conv_1",
        snapshot=_snapshot().model_copy(update={"goal": _snapshot().goal.model_copy(update={"status": "waiting"})}),
        timeline_total=0,
        attention_marker=marker,
    )

    assert response.attention is not None
    assert response.attention.created_at == "2026-06-15T12:00:00+00:00"
    assert response.attention.updated_at == "2026-06-18T12:00:00+00:00"


def test_goal_start_request_rejects_aware_deadline() -> None:
    with pytest.raises(ValidationError, match="deadline_at must be UTC-naive"):
        GoalStartRequest(
            objective="Follow up after the meeting",
            deadline_at=datetime.now(timezone.utc) + timedelta(days=1),
        )


def test_goal_overview_timeline_rejects_invalid_checkpoint_payload_enum() -> None:
    event = _event({"outcome": "made_up"})

    with pytest.raises(ValueError, match="payload.outcome is invalid"):
        goal_overview_response(
            reference_time=_now(),
            conversation_id="conv_1",
            snapshot=_snapshot(),
            timeline_total=1,
            events=[event],
        )


def test_goal_overview_marks_superseded_wait_checkpoints_resolved() -> None:
    stale_wait = _event(
        {
            "outcome": "ask_user",
            "status_message": "I need two details from you to continue.",
        }
    ).model_copy(
        update={
            "id": "gevt_wait_1",
            "sequence": 2,
            "to_status": "waiting",
            "to_version": 2,
            "created_at": _now() + timedelta(minutes=1),
        }
    )
    progress = _event({"outcome": "continue", "summary": "Found the missing details."}).model_copy(
        update={
            "id": "gevt_progress",
            "sequence": 3,
            "from_status": "waiting",
            "to_status": "in_progress",
            "from_version": 2,
            "to_version": 3,
            "created_at": _now() + timedelta(minutes=2),
        }
    )
    current_wait = _event(
        {
            "outcome": "ask_user",
            "status_message": "Please review and approve the invite.",
        }
    ).model_copy(
        update={
            "id": "gevt_wait_2",
            "sequence": 4,
            "from_status": "in_progress",
            "to_status": "waiting",
            "from_version": 3,
            "to_version": 4,
            "created_at": _now() + timedelta(minutes=3),
        }
    )
    snapshot = GoalSnapshot(
        goal=_snapshot().goal.model_copy(
            update={
                "status": "waiting",
                "version": 4,
            }
        )
    )

    response = goal_overview_response(
        reference_time=_now(),
        conversation_id="conv_1",
        snapshot=snapshot,
        timeline_total=3,
        events=[current_wait, stale_wait, progress],
    )

    assert [event.id for event in response.timeline] == ["gevt_wait_1", "gevt_progress", "gevt_wait_2"]
    assert response.timeline[0].is_current_status is False
    assert response.timeline[0].resolved_by_event_id == "gevt_progress"
    assert response.timeline[0].resolved_at == "2026-06-18T12:02:00+00:00"
    assert response.timeline[1].is_current_status is False
    assert response.timeline[1].resolved_by_event_id is None
    assert response.timeline[2].is_current_status is True
    assert response.timeline[2].resolved_by_event_id is None


def test_goal_overview_includes_total_and_truthful_continuation_fields() -> None:
    continuation = _continuation().model_copy(
        update={
            "workflow_id": "workflow_1",
            "workflow_run_id": "run_1",
        }
    )
    response = goal_overview_response(
        reference_time=_now(),
        conversation_id="conv_1",
        snapshot=_snapshot(),
        timeline_total=60,
        continuations=[continuation],
    )

    payload = response.model_dump()
    assert payload["timeline_total"] == 60
    assert payload["continuations"][0]["workflow_id"] == "workflow_1"
    assert payload["continuations"][0]["workflow_run_id"] == "run_1"
    assert "source" not in payload["continuations"][0]


def test_goal_overview_timeline_exposes_actor_and_wait_fire_time() -> None:
    expected_fire_at = _now() + timedelta(hours=1)
    event = _event(
        {
            "outcome": "wait",
            "summary": "Waiting before checking again.",
            "expected_fire_at": expected_fire_at.isoformat(),
        }
    ).model_copy(update={"actor_type": "workflow", "actor_id": "run_1"})

    response = goal_overview_response(
        reference_time=_now(),
        conversation_id="conv_1",
        snapshot=_snapshot(),
        timeline_total=1,
        events=[event],
    )

    timeline_item = response.timeline[0]
    assert timeline_item.actor_type == "workflow"
    assert timeline_item.actor_id == "run_1"
    assert timeline_item.expected_fire_at == expected_fire_at.isoformat()


def test_goal_overview_timeline_exposes_artifact_review_contract() -> None:
    summary = "Review the email draft and send it or reply with edits."
    event = _event(
        {
            "outcome": "ask_user",
            "summary": summary,
            "status_message": summary,
            "attention_marker_kind": "needs_review",
            "metadata": {"waiting_on_artifact": {"artifact_id": "art_email_1"}},
        }
    ).model_copy(update={"source_event_id": "artifact:art_email_1", "to_status": "waiting"})

    response = goal_overview_response(
        reference_time=_now(),
        conversation_id="conv_1",
        snapshot=_snapshot(),
        timeline_total=1,
        events=[event],
    )

    timeline_item = response.timeline[0]
    assert timeline_item.source_event_id == "artifact:art_email_1"
    assert timeline_item.summary == summary
    assert timeline_item.status_message == summary


def test_goal_overview_exposes_the_durable_working_journal() -> None:
    snapshot = GoalSnapshot(
        goal=_snapshot().goal.model_copy(
            update={"extra_metadata": {"goal_journal": "Draft the agenda, then confirm availability."}}
        )
    )

    response = goal_overview_response(
        reference_time=_now(), conversation_id="conv_1", snapshot=snapshot, timeline_total=0
    )

    assert response.goal is not None
    assert response.goal.journal == "Draft the agenda, then confirm availability."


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

    response = goal_overview_response(
        reference_time=_now(), conversation_id="conv_1", snapshot=snapshot, timeline_total=0
    )

    assert response.goal is not None
    assert response.goal.archived_at == "2026-06-18T12:05:00+00:00"
    assert response.goal.elapsed_seconds == 300
    assert response.goal.is_active is False
    assert response.goal.is_paused is False
    assert response.goal.is_archived is True


def test_goal_start_request_builds_domain_create_payload() -> None:
    request = GoalStartRequest(
        objective="Book a meeting with Contact A at Account 1",
        operating_boundaries="Draft external messages for review before sending.",
        criteria=[{"title": "Confirm Contact A's availability"}],
    )

    payload = request.to_goal_create(conversation_id="conv_1", created_by_user_id="auth0|user_test")

    assert payload.conversation_id == "conv_1"
    assert payload.created_by_user_id == "auth0|user_test"
    assert payload.actor_type == "user"
    assert payload.actor_id == "auth0|user_test"
    assert payload.objective == "Book a meeting with Contact A at Account 1"
    assert payload.criteria[0].title == "Confirm Contact A's availability"
    assert payload.metadata == {
        "autonomy": "supervised",
        "operating_boundaries": "Draft external messages for review before sending.",
    }


def test_goal_start_request_rejects_noncanonical_objective() -> None:
    with pytest.raises(ValidationError, match="objective cannot include leading or trailing whitespace"):
        GoalStartRequest(objective=" Book the meeting")


def test_goal_start_request_rejects_noncanonical_operating_boundaries() -> None:
    with pytest.raises(ValidationError, match="operating_boundaries cannot include leading or trailing whitespace"):
        GoalStartRequest(objective="Book the meeting", operating_boundaries=" Draft only")


def test_goal_update_request_builds_domain_payload() -> None:
    request = GoalUpdateRequest(
        expected_version=3,
        summary="The deadline moved.",
        deadline_at=datetime.now() + timedelta(days=2),
        operating_boundaries="Draft external messages for review before sending.",
    )

    payload = request.to_goal_details_update(actor_id="auth0|user_test")

    assert payload.expected_version == 3
    assert payload.actor_type == "user"
    assert payload.actor_id == "auth0|user_test"
    assert payload.summary == "The deadline moved."
    assert payload.deadline_at == request.deadline_at.replace(tzinfo=timezone.utc)
    assert payload.metadata == {"operating_boundaries": "Draft external messages for review before sending."}


def test_goal_update_request_rejects_empty_update() -> None:
    with pytest.raises(ValidationError, match="must include objective"):
        GoalUpdateRequest(expected_version=3, summary="No change.")


def test_goal_update_request_rejects_clear_deadline_with_deadline_at() -> None:
    with pytest.raises(ValidationError, match="deadline_at and clear_deadline cannot both be set"):
        GoalUpdateRequest(
            expected_version=3,
            summary="Clear the deadline.",
            deadline_at=datetime.now() + timedelta(days=2),
            clear_deadline=True,
        )


def test_goal_update_request_rejects_noncanonical_summary() -> None:
    with pytest.raises(ValidationError, match="summary cannot include leading or trailing whitespace"):
        GoalUpdateRequest(expected_version=3, summary=" No change.", objective="Book the meeting")


def test_goal_update_request_rejects_coerced_version() -> None:
    with pytest.raises(ValidationError, match="expected_version"):
        GoalUpdateRequest(expected_version="3", summary="Update the goal.", objective="Book the meeting")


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


def test_goal_continuation_callback_request_rejects_noncanonical_summary() -> None:
    with pytest.raises(ValidationError, match="summary"):
        GoalContinuationCallbackRequest(idempotency_key="reply_1", summary=" Reply webhook received")


def test_goal_continuation_callback_request_requires_idempotency_key() -> None:
    with pytest.raises(ValidationError, match="idempotency_key"):
        GoalContinuationCallbackRequest()


def test_goal_continuation_callback_request_rejects_client_controlled_actor_type() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        GoalContinuationCallbackRequest(idempotency_key="reply_1", actor_type="agent")
