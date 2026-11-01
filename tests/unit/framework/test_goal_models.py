from __future__ import annotations

from datetime import datetime, timedelta

from pydantic import ValidationError
import pytest

from framework.goals.budget_context import GOAL_BUDGET_CONTEXT_METADATA_KEY
from framework.goals.knowledge_base_context import GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY
from framework.goals.metadata import validate_goal_metadata_update
from framework.goals.models import (
    GoalCheckpoint,
    GoalContinuationCreate,
    GoalContinuationData,
    GoalContinuationRequest,
    GoalContractError,
    GoalCreate,
    GoalCriterionData,
    GoalCriterionUpdate,
    GoalDetailsUpdate,
    GoalEventData,
    GoalEvidence,
    GoalRunData,
    GoalSnapshot,
    validate_completed_checkpoint,
    validate_goal_transition,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _now() -> datetime:
    return datetime(2026, 6, 18, 12, 0, 0)


def _criterion(criterion_id: str, status: str = "pending") -> GoalCriterionData:
    return GoalCriterionData(
        id=criterion_id,
        goal_id="goal_1",
        title=f"Criterion {criterion_id}",
        status=status,
        ordinal=0,
        evidence=[],
        created_at=_now(),
        updated_at=_now(),
    )


def _evidence(summary: str = "Verified in the conversation") -> GoalEvidence:
    return GoalEvidence(source_type="tool_result", source_id="tool_result_1", summary=summary)


def test_goal_create_rejects_noncanonical_objective() -> None:
    with pytest.raises(ValidationError, match="objective cannot include leading or trailing whitespace"):
        GoalCreate(
            conversation_id="conv_1",
            objective=" ship the thing ",
            actor_type="agent",
            actor_id="call_1",
        )


def test_goal_creation_contracts_require_non_system_actor_ids() -> None:
    with pytest.raises(ValidationError, match="actor_id is required unless actor_type is system"):
        GoalCreate(
            conversation_id="conv_1",
            objective="Ship the thing",
            actor_type="agent",
            actor_id=None,
        )

    with pytest.raises(ValidationError, match="actor_id is required unless actor_type is system"):
        GoalContinuationCreate(
            goal_id="goal_1",
            summary="Waiting for reply",
            actor_type="agent",
            actor_id=None,
            idempotency_key="wait_1",
        )


def test_goal_details_update_requires_meaningful_definition_change() -> None:
    with pytest.raises(ValidationError, match="must include objective"):
        GoalDetailsUpdate(expected_version=1, actor_type="agent", summary="No change.")


@pytest.mark.parametrize(
    "payload",
    [
        lambda: GoalDetailsUpdate(
            expected_version=1,
            actor_type="agent",
            summary="Replace attribution.",
            metadata={GOAL_BUDGET_CONTEXT_METADATA_KEY: {}},
        ),
        lambda: GoalCheckpoint(
            expected_version=1,
            outcome="continue",
            actor_type="agent",
            metadata={GOAL_BUDGET_CONTEXT_METADATA_KEY: {}},
        ),
    ],
)
def test_goal_mutations_cannot_replace_server_issued_budget_context(payload) -> None:
    with pytest.raises(ValidationError, match="cannot replace the server-issued goal budget context"):
        payload()


@pytest.mark.parametrize("replacement", [None, {"inventory": True}])
@pytest.mark.parametrize(
    "payload",
    [
        lambda replacement: GoalDetailsUpdate(
            expected_version=1,
            actor_type="agent",
            summary="Replace scope.",
            metadata={GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY: replacement},
        ),
        lambda replacement: GoalCheckpoint(
            expected_version=1,
            outcome="continue",
            actor_type="agent",
            metadata={GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY: replacement},
        ),
    ],
)
def test_goal_mutations_cannot_replace_server_issued_kb_scope(payload, replacement) -> None:
    with pytest.raises(ValidationError, match="cannot replace the server-issued goal knowledge-base scope"):
        payload(replacement)


def test_goal_details_update_rejects_ambiguous_deadline_update() -> None:
    with pytest.raises(ValidationError, match="cannot both be set"):
        GoalDetailsUpdate(
            expected_version=1,
            actor_type="agent",
            summary="Move the deadline.",
            deadline_at=datetime.now() + timedelta(days=7),
            clear_deadline=True,
        )


def test_goal_details_update_rejects_noncanonical_objective() -> None:
    with pytest.raises(ValidationError, match="objective cannot include leading or trailing whitespace"):
        GoalDetailsUpdate(
            expected_version=1,
            actor_type="agent",
            summary="Update the objective.",
            objective=" Ship the thing",
        )


def test_goal_checkpoint_requires_actionable_update() -> None:
    with pytest.raises(ValidationError, match="checkpoint must include"):
        GoalCheckpoint(expected_version=1, outcome="continue", actor_type="agent")


def test_goal_checkpoint_completion_requires_evidence() -> None:
    with pytest.raises(ValidationError, match="completion-grade evidence"):
        GoalCheckpoint(expected_version=1, outcome="complete", actor_type="agent")


def test_goal_evidence_requires_source_id() -> None:
    with pytest.raises(ValidationError, match="source_id"):
        GoalEvidence(source_type="tool_result", summary="Verified by tool")


def test_satisfied_criterion_update_requires_evidence() -> None:
    with pytest.raises(ValidationError, match="completion-grade evidence"):
        GoalCriterionUpdate(criterion_id="gcrit_1", status="satisfied")


def test_blocked_checkpoint_requires_status_message() -> None:
    with pytest.raises(ValidationError, match="status_message is required"):
        GoalCheckpoint(
            expected_version=1,
            outcome="block",
            actor_type="agent",
            evidence=[_evidence()],
        )


def test_wait_checkpoint_requires_status_message() -> None:
    with pytest.raises(ValidationError, match="status_message is required"):
        GoalCheckpoint(
            expected_version=1,
            outcome="wait",
            actor_type="agent",
            summary="Waiting for a calendar reply",
        )


def test_checkpoint_rejects_status_override() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        GoalCheckpoint(
            expected_version=1,
            outcome="ask_user",
            actor_type="agent",
            status="blocked",
            status_message="Need user input",
        )


def test_checkpoint_rejects_attention_marker_without_ask_user() -> None:
    with pytest.raises(ValidationError, match="attention_marker_kind can only be set"):
        GoalCheckpoint(
            expected_version=1,
            outcome="wait",
            actor_type="agent",
            status_message="Waiting for an external reply",
            attention_marker_kind="needs_reply",
        )


def test_goal_snapshot_open_and_agent_active_exclude_archived_goals() -> None:
    snapshot = GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Finish the rollout",
            status="paused",
            version=4,
            created_at=_now(),
            updated_at=_now(),
            archived_at=_now(),
        )
    )

    assert snapshot.is_open is False
    assert snapshot.is_agent_active is False


def test_checkpoint_rejects_unknown_attention_marker_kind() -> None:
    with pytest.raises(ValidationError, match="attention_marker_kind"):
        GoalCheckpoint(
            expected_version=1,
            outcome="ask_user",
            actor_type="agent",
            status_message="Need user input",
            attention_marker_kind="needs_escalation",
        )


def test_continue_checkpoint_allows_progress_summary_without_status_message() -> None:
    checkpoint = GoalCheckpoint(
        expected_version=1,
        outcome="continue",
        actor_type="agent",
        summary="Made progress and will continue.",
    )

    assert checkpoint.summary == "Made progress and will continue."


def test_goal_metadata_rejects_nested_non_json_values() -> None:
    with pytest.raises(ValidationError, match="must be JSON serializable"):
        GoalCreate(
            conversation_id="conv_1",
            objective="Ship the thing",
            actor_type="agent",
            actor_id="call_1",
            metadata={"bad": object()},
        )


def test_goal_json_object_fields_reject_explicit_null() -> None:
    with pytest.raises(ValidationError, match="metadata must be a JSON object"):
        GoalCreate(
            conversation_id="conv_1",
            objective="Ship the thing",
            actor_type="agent",
            actor_id="call_1",
            metadata=None,
        )

    with pytest.raises(ValidationError, match="expected_event must be a JSON object"):
        GoalContinuationCreate(
            goal_id="goal_1",
            summary="Waiting for reply",
            actor_type="agent",
            actor_id="call_1",
            expected_event=None,
            idempotency_key="wait_reply_1",
        )


def test_goal_continuation_request_requires_idempotency_key() -> None:
    with pytest.raises(ValidationError, match="idempotency_key"):
        GoalContinuationRequest()


def test_goal_continuation_request_rejects_noncanonical_identifiers() -> None:
    with pytest.raises(ValidationError, match="idempotency_key cannot include leading or trailing whitespace"):
        GoalContinuationRequest(idempotency_key=" reply_1")


def test_goal_continuation_create_requires_user_visible_summary() -> None:
    continuation = GoalContinuationCreate(
        goal_id="goal_1",
        summary="Waiting for Contact A to reply",
        actor_type="agent",
        actor_id="call_1",
        workflow_id="workflow_1",
        workflow_run_id="run_1",
        expected_event={"event": "email_reply"},
        idempotency_key="wait_reply_1",
    )

    assert continuation.goal_id == "goal_1"
    assert continuation.summary == "Waiting for Contact A to reply"
    assert continuation.expected_event == {"event": "email_reply"}


def test_goal_continuation_create_requires_idempotency_key() -> None:
    with pytest.raises(ValidationError, match="idempotency_key"):
        GoalContinuationCreate(
            goal_id="goal_1",
            summary="Waiting for reply",
            actor_type="agent",
            actor_id="call_1",
        )

    with pytest.raises(ValidationError, match="idempotency_key cannot include leading or trailing whitespace"):
        GoalContinuationCreate(
            goal_id="goal_1",
            summary="Waiting for reply",
            actor_type="agent",
            actor_id="call_1",
            idempotency_key=" wait_1",
        )


def test_goal_continuation_create_rejects_noncanonical_values() -> None:
    with pytest.raises(ValidationError, match="goal_id cannot include leading or trailing whitespace"):
        GoalContinuationCreate(
            goal_id=" goal_1",
            summary="Waiting for reply",
            actor_type="agent",
            actor_id="call_1",
            idempotency_key="wait_1",
        )

    with pytest.raises(ValidationError, match="continuation.summary cannot include leading or trailing whitespace"):
        GoalContinuationCreate(
            goal_id="goal_1",
            summary=" Waiting for reply",
            actor_type="agent",
            actor_id="call_1",
            idempotency_key="wait_1",
        )

    with pytest.raises(ValidationError, match="expected_event must be a JSON object"):
        GoalContinuationCreate(
            goal_id="goal_1",
            summary="Waiting for reply",
            actor_type="agent",
            actor_id="call_1",
            expected_event=["email_reply"],
            idempotency_key="wait_1",
        )


def test_goal_continuation_data_versions_must_be_positive() -> None:
    with pytest.raises(ValidationError, match="goal_version"):
        GoalContinuationData(
            id="gcont_1",
            goal_id="goal_1",
            conversation_id="conv_1",
            goal_version=0,
            status="active",
            summary="Waiting for reply",
            created_at=_now(),
            updated_at=_now(),
        )


def test_goal_event_versions_must_be_positive() -> None:
    with pytest.raises(ValidationError, match="from_version"):
        GoalEventData(
            id="gevt_1",
            goal_id="goal_1",
            conversation_id="conv_1",
            sequence=1,
            event_type="checkpointed",
            actor_type="agent",
            from_version=0,
            to_version=1,
            created_at=_now(),
        )


def test_completed_checkpoint_rejects_incomplete_criteria() -> None:
    checkpoint = GoalCheckpoint(
        expected_version=2,
        outcome="complete",
        actor_type="agent",
        evidence=[_evidence("Final response delivered")],
    )

    with pytest.raises(GoalContractError, match="incomplete criteria"):
        validate_completed_checkpoint([_criterion("gcrit_1", "pending")], checkpoint)


def test_completed_checkpoint_rejects_zero_criteria() -> None:
    checkpoint = GoalCheckpoint(
        expected_version=2,
        outcome="complete",
        actor_type="agent",
        evidence=[_evidence("The objective appears complete")],
    )

    with pytest.raises(GoalContractError) as exc_info:
        validate_completed_checkpoint([], checkpoint)

    assert str(exc_info.value) == (
        "This goal has no success criteria. Define what done means with update_goal_criteria "
        "(or confirm criteria with the user), then complete with evidence per criterion."
    )


def test_completed_checkpoint_accepts_satisfied_criteria_with_evidence() -> None:
    checkpoint = GoalCheckpoint(
        expected_version=2,
        outcome="complete",
        actor_type="agent",
        evidence=[_evidence("All user-visible requirements were delivered")],
        criterion_updates=[
            GoalCriterionUpdate(
                criterion_id="gcrit_1",
                status="satisfied",
                evidence=[_evidence("Criterion was verified")],
            )
        ],
    )

    validate_completed_checkpoint([_criterion("gcrit_1", "pending")], checkpoint)


def test_cancelled_checkpoint_does_not_require_criteria() -> None:
    checkpoint = GoalCheckpoint(
        expected_version=2,
        outcome="cancel",
        actor_type="agent",
        summary="The user cancelled the goal.",
        status_message="The user cancelled the goal.",
    )

    validate_completed_checkpoint([], checkpoint)


def test_terminal_goals_cannot_be_reopened() -> None:
    with pytest.raises(GoalContractError, match="Terminal goals cannot be checkpointed"):
        validate_goal_transition("completed", "in_progress")


def test_terminal_goals_cannot_be_checkpointed_in_place() -> None:
    with pytest.raises(GoalContractError, match="Terminal goals cannot be checkpointed"):
        validate_goal_transition("completed", "completed")


def test_paused_goal_can_only_be_cancelled() -> None:
    validate_goal_transition("paused", "cancelled")

    for next_status in ("in_progress", "waiting", "completed"):
        with pytest.raises(GoalContractError, match="Paused goals must be resumed before checkpointing"):
            validate_goal_transition("paused", next_status)


def test_generic_metadata_cannot_write_goal_summary_keys() -> None:
    with pytest.raises(ValueError, match="reserved goal metadata keys"):
        validate_goal_metadata_update({"active_goal_event_sequence": 4})

    with pytest.raises(ValueError, match="reserved goal metadata keys"):
        validate_goal_metadata_update({GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY: None})
