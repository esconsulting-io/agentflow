from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from framework.goals.models import (
    GoalCheckpoint,
    GoalContractError,
    GoalCriterionData,
    GoalEventData,
    GoalRunData,
    GoalSnapshot,
    validate_completed_checkpoint,
)
from framework.services import goal_checkpoint_controller
from framework.services.goal_checkpoint_controller import (
    GoalCheckpointRunResult,
    GoalControllerCriterionDecision,
    GoalControllerDecision,
    GoalControllerEvidenceDecision,
    GoalControllerEvidenceSource,
    checkpoint_active_goal_after_completed_run,
    checkpoint_active_goal_after_run_best_effort,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _now() -> datetime:
    return datetime(2026, 6, 19, 12, 0, 0)


def _snapshot() -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Answer the user's question",
            status="in_progress",
            version=2,
            extra_metadata={},
            created_at=_now(),
            updated_at=_now(),
        ),
        criteria=[
            GoalCriterionData(
                id="gcrit_1",
                goal_id="goal_1",
                title="Provide the final answer",
                status="pending",
                ordinal=0,
                evidence=[],
                created_at=_now(),
                updated_at=_now(),
            )
        ],
    )


def _event(event_type: str, *, from_version: int = 2, to_version: int = 3) -> GoalEventData:
    return GoalEventData(
        id=f"gevt_{event_type}",
        goal_id="goal_1",
        conversation_id="conv_1",
        sequence=3,
        event_type=event_type,
        actor_type="agent",
        actor_id="call_1",
        from_status="in_progress",
        to_status="in_progress",
        from_version=from_version,
        to_version=to_version,
        payload={"summary": event_type},
        created_at=_now(),
    )


def test_stale_goal_context_allows_details_update_version_bump() -> None:
    snapshot = _snapshot().model_copy(update={"goal": _snapshot().goal.model_copy(update={"version": 3})})

    assert (
        goal_checkpoint_controller._should_skip_stale_goal_context(
            snapshot,
            expected_goal_version=2,
            recent_events=[_event("details_updated")],
        )
        is False
    )


def _part(
    part_id: str,
    part_type: str,
    content: str | None = None,
    *,
    parent_call_id: str | None = None,
    tool_name: str | None = None,
    status: str | None = None,
    output_data: dict[str, Any] | None = None,
) -> Any:
    return SimpleNamespace(
        id=part_id,
        part_type=part_type,
        parent_call_id=parent_call_id,
        extra_metadata={},
        content=content,
        tool_name=tool_name,
        status=status,
        output_data=output_data,
        error_info=None,
    )


def test_decision_response_format_disallows_criterion_updates_without_criteria() -> None:
    response_format = goal_checkpoint_controller._decision_response_format([])

    criterion_updates = response_format["json_schema"]["schema"]["properties"]["criterion_updates"]
    outcome_values = response_format["json_schema"]["schema"]["properties"]["outcome"]["enum"]
    assert criterion_updates["maxItems"] == 0
    assert "complete" not in outcome_values
    assert "wait" not in outcome_values
    assert response_format["json_schema"]["schema"]["properties"]["attention_marker_kind"]["enum"] == [
        "none",
        "needs_approval",
        "needs_reply",
        "needs_review",
    ]
    evidence_schema = response_format["json_schema"]["schema"]["properties"]["evidence"]["items"]
    assert evidence_schema["properties"]["source_id"]["minLength"] == 1
    assert evidence_schema["properties"]["summary"]["minLength"] == 1
    assert "attention_marker_kind" in response_format["json_schema"]["schema"]["required"]


def test_decision_response_format_allows_completion_with_criteria() -> None:
    response_format = goal_checkpoint_controller._decision_response_format(["gcrit_1"])

    outcome_values = response_format["json_schema"]["schema"]["properties"]["outcome"]["enum"]
    assert "complete" in outcome_values


def test_controller_prompt_prioritizes_user_attention_and_durable_wait_evidence() -> None:
    prompt = goal_checkpoint_controller._SYSTEM_PROMPT

    assert "goal verifier and checkpoint coach" in prompt
    assert "main agent owns intentional state updates" in prompt
    assert "require tool_result or workflow_event evidence" in prompt
    assert "do not recommend completion" in prompt
    assert "zero success criteria" in prompt
    assert "criterion additions are not the controller's job" in prompt.lower()


async def test_checkpoint_after_run_best_effort_skips_without_goal_context() -> None:
    result = await checkpoint_active_goal_after_run_best_effort(
        conversation_id="conv_1",
        root_call_id="root_1",
        status="completed",
    )

    assert result is None


async def test_checkpoint_after_completed_run_records_evidence_backed_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _snapshot()
    recorded: dict[str, Any] = {}

    async def _get_goal(goal_id: str) -> GoalSnapshot:
        assert goal_id == "goal_1"
        return snapshot

    async def _get_parts(*_args: object, **_kwargs: object) -> list[Any]:
        return [
            _part("part_user", "user", "What is 2+2?"),
            _part(
                "part_tool",
                "tool_response",
                tool_name="calculator",
                status="completed",
                output_data={"answer": 4},
            ),
            _part("part_agent", "agent_text", "2+2 is 4."),
        ]

    async def _record_checkpoint(goal_id: str, checkpoint: GoalCheckpoint) -> GoalSnapshot:
        recorded["goal_id"] = goal_id
        recorded["checkpoint"] = checkpoint
        return snapshot

    async def _has_event_idempotency_key(goal_id: str, idempotency_key: str) -> bool:
        assert goal_id == "goal_1"
        assert idempotency_key == goal_checkpoint_controller._idempotency_key("goal_1", "root_1")
        return False

    async def _list_recent_events(*_args: object, **_kwargs: object) -> list[Any]:
        return []

    async def _evaluator(
        _snapshot: GoalSnapshot,
        visible_turn: Any,
        evidence_sources: list[GoalControllerEvidenceSource],
    ) -> GoalControllerDecision:
        assert [message.id for message in visible_turn] == ["part_user", "part_agent"]
        assert {(source.source_type, source.id) for source in evidence_sources} == {
            ("conversation_part", "part_user"),
            ("conversation_part", "part_agent"),
            ("tool_result", "part_tool"),
        }
        return GoalControllerDecision(
            should_checkpoint=True,
            outcome="complete",
            summary="Answered the user's question.",
            status_message="",
            attention_marker_kind="none",
            criterion_updates=[
                GoalControllerCriterionDecision(
                    criterion_id="gcrit_1",
                    status="satisfied",
                    note="The assistant gave the final answer.",
                    evidence=[
                        GoalControllerEvidenceDecision(
                            source_type="tool_result",
                            source_id="part_tool",
                            summary="The calculator returned 4.",
                        )
                    ],
                )
            ],
            evidence=[],
        )

    monkeypatch.setattr(goal_checkpoint_controller.GoalService, "get_goal", staticmethod(_get_goal))
    monkeypatch.setattr(
        goal_checkpoint_controller.GoalService,
        "has_event_idempotency_key",
        staticmethod(_has_event_idempotency_key),
    )
    monkeypatch.setattr(
        goal_checkpoint_controller.GoalService,
        "list_recent_events",
        staticmethod(_list_recent_events),
    )
    monkeypatch.setattr(
        goal_checkpoint_controller.ConversationService,
        "get_conversation_parts",
        staticmethod(_get_parts),
    )
    monkeypatch.setattr(
        goal_checkpoint_controller.GoalService,
        "record_checkpoint",
        staticmethod(_record_checkpoint),
    )

    result = await checkpoint_active_goal_after_completed_run(
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
        evaluator_func=_evaluator,
    )

    assert result is snapshot
    assert recorded["goal_id"] == "goal_1"
    checkpoint = recorded["checkpoint"]
    assert checkpoint.expected_version == 2
    assert checkpoint.actor_type == "system"
    assert checkpoint.actor_id == "goal_controller"
    assert checkpoint.outcome == "complete"
    assert checkpoint.summary == "Answered the user's question."
    assert checkpoint.status_message is None
    assert checkpoint.idempotency_key.startswith("goal_checkpoint:")
    assert checkpoint.metadata["controller"] == "goal_checkpoint_controller"
    assert checkpoint.metadata["root_call_id"] == "root_1"
    criterion_update = checkpoint.criterion_updates[0]
    assert criterion_update.criterion_id == "gcrit_1"
    assert criterion_update.status == "satisfied"
    assert criterion_update.evidence[0].source_type == "tool_result"
    assert criterion_update.evidence[0].source_id == "part_tool"


async def test_zero_criteria_controller_completion_is_rejected_by_domain_validator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _snapshot().model_copy(update={"criteria": []})
    record_checkpoint = AsyncMock()

    async def _record_checkpoint(goal_id: str, checkpoint: GoalCheckpoint) -> GoalSnapshot:
        assert goal_id == "goal_1"
        validate_completed_checkpoint(snapshot.criteria, checkpoint)
        pytest.fail("zero-criteria completion reached the persistence path")

    async def _evaluator(*_args: object) -> GoalControllerDecision:
        return GoalControllerDecision(
            should_checkpoint=True,
            outcome="complete",
            summary="The goal is complete.",
            status_message="",
            attention_marker_kind="none",
            criterion_updates=[],
            evidence=[
                GoalControllerEvidenceDecision(
                    source_type="conversation_part",
                    source_id="part_agent",
                    summary="The assistant reported the work complete.",
                )
            ],
        )

    record_checkpoint.side_effect = _record_checkpoint
    monkeypatch.setattr(
        goal_checkpoint_controller.GoalService,
        "has_event_idempotency_key",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(goal_checkpoint_controller.GoalService, "get_goal", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(goal_checkpoint_controller.GoalService, "list_recent_events", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        goal_checkpoint_controller.ConversationService,
        "get_conversation_parts",
        AsyncMock(return_value=[_part("part_agent", "agent_text", "The work is complete.")]),
    )
    monkeypatch.setattr(goal_checkpoint_controller.GoalService, "record_checkpoint", record_checkpoint)

    with pytest.raises(GoalContractError, match="update_goal_criteria"):
        await checkpoint_active_goal_after_completed_run(
            conversation_id="conv_1",
            root_call_id="root_1",
            goal_id="goal_1",
            expected_goal_version=2,
            evaluator_func=_evaluator,
        )

    record_checkpoint.assert_awaited_once()


def test_decision_to_checkpoint_preserves_ask_user_attention_marker_kind() -> None:
    checkpoint = goal_checkpoint_controller._decision_to_checkpoint(
        _snapshot(),
        GoalControllerDecision(
            should_checkpoint=True,
            outcome="ask_user",
            summary="Need the user to approve the invite.",
            status_message="Approve the invite before I send it.",
            attention_marker_kind="needs_approval",
            criterion_updates=[],
            evidence=[],
        ),
        [],
        root_call_id="root_1",
        idempotency_key="idem_1",
    )

    assert checkpoint is not None
    assert checkpoint.outcome == "ask_user"
    assert checkpoint.attention_marker_kind == "needs_approval"


def test_decision_to_checkpoint_defaults_ask_user_attention_marker_kind_to_reply() -> None:
    checkpoint = goal_checkpoint_controller._decision_to_checkpoint(
        _snapshot(),
        GoalControllerDecision(
            should_checkpoint=True,
            outcome="ask_user",
            summary="Need the user's answer.",
            status_message="Which contact should I use?",
            attention_marker_kind="none",
            criterion_updates=[],
            evidence=[],
        ),
        [],
        root_call_id="root_1",
        idempotency_key="idem_1",
    )

    assert checkpoint is not None
    assert checkpoint.attention_marker_kind == "needs_reply"


def test_decision_to_checkpoint_rejects_attention_marker_for_non_user_outcome() -> None:
    with pytest.raises(ValueError, match="attention_marker_kind must be 'none'"):
        goal_checkpoint_controller._decision_to_checkpoint(
            _snapshot(),
            GoalControllerDecision(
                should_checkpoint=True,
                outcome="continue",
                summary="Made progress.",
                status_message="",
                attention_marker_kind="needs_reply",
                criterion_updates=[],
                evidence=[],
            ),
            [],
            root_call_id="root_1",
            idempotency_key="idem_1",
        )


def test_decision_to_checkpoint_rejects_non_empty_noop() -> None:
    with pytest.raises(ValueError, match="noop decisions must use outcome='none'"):
        goal_checkpoint_controller._decision_to_checkpoint(
            _snapshot(),
            GoalControllerDecision(
                should_checkpoint=False,
                outcome="complete",
                summary="Done.",
                status_message="",
                attention_marker_kind="none",
                criterion_updates=[],
                evidence=[],
            ),
            [],
            root_call_id="root_1",
            idempotency_key="idem_1",
        )


def test_decision_to_checkpoint_rejects_invalid_evidence_source() -> None:
    with pytest.raises(ValueError, match="evidence source"):
        goal_checkpoint_controller._decision_to_checkpoint(
            _snapshot(),
            GoalControllerDecision(
                should_checkpoint=True,
                outcome="continue",
                summary="Made progress.",
                status_message="",
                attention_marker_kind="none",
                criterion_updates=[],
                evidence=[
                    GoalControllerEvidenceDecision(
                        source_type="conversation_part",
                        source_id="part_missing",
                        summary="Unavailable source.",
                    )
                ],
            ),
            [GoalControllerEvidenceSource(source_type="conversation_part", id="part_agent", summary="assistant")],
            root_call_id="root_1",
            idempotency_key="idem_1",
        )


def test_decision_to_checkpoint_rejects_completion_grade_criterion_without_evidence() -> None:
    with pytest.raises(ValueError, match="requires evidence"):
        goal_checkpoint_controller._decision_to_checkpoint(
            _snapshot(),
            GoalControllerDecision(
                should_checkpoint=True,
                outcome="continue",
                summary="Made progress.",
                status_message="",
                attention_marker_kind="none",
                criterion_updates=[
                    GoalControllerCriterionDecision(
                        criterion_id="gcrit_1",
                        status="satisfied",
                        note="The criterion is done.",
                        evidence=[],
                    )
                ],
                evidence=[],
            ),
            [],
            root_call_id="root_1",
            idempotency_key="idem_1",
        )


def test_decision_to_checkpoint_does_not_keyword_block_missing_info_completion() -> None:
    snapshot = _snapshot().model_copy(
        update={
            "goal": _snapshot().goal.model_copy(
                update={"objective": "Create a launch blurb for the product I name later"}
            ),
            "criteria": [_snapshot().criteria[0].model_copy(update={"title": "Write the launch blurb"})],
        }
    )
    decision = GoalControllerDecision(
        should_checkpoint=True,
        outcome="complete",
        summary="The assistant wrote the launch blurb after the user named the product.",
        status_message="",
        attention_marker_kind="none",
        criterion_updates=[
            GoalControllerCriterionDecision(
                criterion_id="gcrit_1",
                status="satisfied",
                note="The visible assistant message contains the requested launch blurb.",
                evidence=[
                    GoalControllerEvidenceDecision(
                        source_type="conversation_part",
                        source_id="part_agent",
                        summary="Assistant wrote the launch blurb.",
                    )
                ],
            )
        ],
        evidence=[],
    )

    checkpoint = goal_checkpoint_controller._decision_to_checkpoint(
        snapshot,
        decision,
        [GoalControllerEvidenceSource(source_type="conversation_part", id="part_agent", summary="assistant")],
        root_call_id="root_1",
        idempotency_key="idem_1",
    )

    assert checkpoint is not None
    assert checkpoint.outcome == "complete"
    assert checkpoint.criterion_updates[0].status == "satisfied"


async def test_checkpoint_after_completed_run_skips_committed_controller_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluator_called = False

    async def _has_event_idempotency_key(goal_id: str, idempotency_key: str) -> bool:
        assert goal_id == "goal_1"
        assert idempotency_key == goal_checkpoint_controller._idempotency_key("goal_1", "root_1")
        return True

    async def _get_goal(goal_id: str) -> GoalSnapshot:
        assert goal_id == "goal_1"
        return _snapshot()

    async def _get_parts(*_args: object, **_kwargs: object) -> list[Any]:
        raise AssertionError("committed checkpoint should skip transcript loading")

    async def _record_checkpoint(*_args: object, **_kwargs: object) -> GoalSnapshot:
        raise AssertionError("committed checkpoint should skip writes")

    async def _evaluator(*_args: object, **_kwargs: object) -> GoalControllerDecision:
        nonlocal evaluator_called
        evaluator_called = True
        raise AssertionError("committed checkpoint should skip evaluation")

    monkeypatch.setattr(
        goal_checkpoint_controller.GoalService,
        "has_event_idempotency_key",
        staticmethod(_has_event_idempotency_key),
    )
    monkeypatch.setattr(goal_checkpoint_controller.GoalService, "get_goal", staticmethod(_get_goal))
    monkeypatch.setattr(
        goal_checkpoint_controller.ConversationService,
        "get_conversation_parts",
        staticmethod(_get_parts),
    )
    monkeypatch.setattr(
        goal_checkpoint_controller.GoalService,
        "record_checkpoint",
        staticmethod(_record_checkpoint),
    )

    result = await checkpoint_active_goal_after_completed_run(
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
        evaluator_func=_evaluator,
    )

    assert result is None
    assert evaluator_called is False


async def test_checkpoint_after_completed_run_skips_stale_goal_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stale_snapshot = _snapshot().model_copy(update={"goal": _snapshot().goal.model_copy(update={"version": 3})})

    async def _has_event_idempotency_key(_goal_id: str, _idempotency_key: str) -> bool:
        return False

    async def _get_goal(goal_id: str) -> GoalSnapshot:
        assert goal_id == "goal_1"
        return stale_snapshot

    async def _get_parts(*_args: object, **_kwargs: object) -> list[Any]:
        raise AssertionError("stale goal context should skip transcript loading")

    async def _list_events_after_version(*_args: object, **_kwargs: object) -> list[GoalEventData]:
        return [_event("checkpointed")]

    async def _evaluator(*_args: object, **_kwargs: object) -> GoalControllerDecision:
        raise AssertionError("stale goal context should skip evaluation")

    monkeypatch.setattr(
        goal_checkpoint_controller.GoalService,
        "has_event_idempotency_key",
        staticmethod(_has_event_idempotency_key),
    )
    monkeypatch.setattr(goal_checkpoint_controller.GoalService, "get_goal", staticmethod(_get_goal))
    monkeypatch.setattr(
        goal_checkpoint_controller.GoalService,
        "list_events_after_version",
        staticmethod(_list_events_after_version),
    )
    monkeypatch.setattr(
        goal_checkpoint_controller.ConversationService,
        "get_conversation_parts",
        staticmethod(_get_parts),
    )

    result = await checkpoint_active_goal_after_completed_run(
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
        evaluator_func=_evaluator,
    )

    assert result is None


async def test_checkpoint_after_completed_run_rechecks_after_journal_only_version_bump(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _snapshot().model_copy(update={"goal": _snapshot().goal.model_copy(update={"version": 3})})
    recorded: dict[str, GoalCheckpoint] = {}

    async def _has_event_idempotency_key(_goal_id: str, _idempotency_key: str) -> bool:
        return False

    async def _get_goal(goal_id: str) -> GoalSnapshot:
        assert goal_id == "goal_1"
        return snapshot

    async def _list_events_after_version(*_args: object, **_kwargs: object) -> list[GoalEventData]:
        return [_event("journal_updated")]

    async def _list_recent_events(*_args: object, **_kwargs: object) -> list[GoalEventData]:
        return []

    async def _get_parts(*_args: object, **_kwargs: object) -> list[Any]:
        return [
            _part("part_user", "user", "Can you do it?"),
            _part("part_agent", "agent_text", "I need your approval before sending this."),
        ]

    async def _evaluator(
        seen_snapshot: GoalSnapshot,
        _visible_turn: Any,
        _evidence_sources: list[GoalControllerEvidenceSource],
    ) -> GoalControllerDecision:
        assert seen_snapshot.goal.version == 3
        return GoalControllerDecision(
            should_checkpoint=True,
            outcome="ask_user",
            summary="Prepared the next step and needs approval.",
            status_message="Waiting for user approval before sending.",
            attention_marker_kind="needs_approval",
            criterion_updates=[],
            evidence=[],
        )

    async def _record_checkpoint(_goal_id: str, checkpoint: GoalCheckpoint) -> GoalSnapshot:
        recorded["checkpoint"] = checkpoint
        return snapshot

    monkeypatch.setattr(
        goal_checkpoint_controller.GoalService,
        "has_event_idempotency_key",
        staticmethod(_has_event_idempotency_key),
    )
    monkeypatch.setattr(goal_checkpoint_controller.GoalService, "get_goal", staticmethod(_get_goal))
    monkeypatch.setattr(
        goal_checkpoint_controller.GoalService,
        "list_events_after_version",
        staticmethod(_list_events_after_version),
    )
    monkeypatch.setattr(
        goal_checkpoint_controller.GoalService,
        "list_recent_events",
        staticmethod(_list_recent_events),
    )
    monkeypatch.setattr(
        goal_checkpoint_controller.ConversationService,
        "get_conversation_parts",
        staticmethod(_get_parts),
    )
    monkeypatch.setattr(
        goal_checkpoint_controller.GoalService,
        "record_checkpoint",
        staticmethod(_record_checkpoint),
    )

    result = await checkpoint_active_goal_after_completed_run(
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
        evaluator_func=_evaluator,
    )

    assert result is snapshot
    assert recorded["checkpoint"].expected_version == 3
    assert recorded["checkpoint"].outcome == "ask_user"


async def test_checkpoint_after_completed_run_skips_paused_goal_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paused_snapshot = _snapshot().model_copy(update={"goal": _snapshot().goal.model_copy(update={"status": "paused"})})

    async def _has_event_idempotency_key(_goal_id: str, _idempotency_key: str) -> bool:
        return False

    async def _get_goal(goal_id: str) -> GoalSnapshot:
        assert goal_id == "goal_1"
        return paused_snapshot

    async def _get_parts(*_args: object, **_kwargs: object) -> list[Any]:
        raise AssertionError("paused goal context should skip transcript loading")

    async def _evaluator(*_args: object, **_kwargs: object) -> GoalControllerDecision:
        raise AssertionError("paused goal context should skip evaluation")

    monkeypatch.setattr(
        goal_checkpoint_controller.GoalService,
        "has_event_idempotency_key",
        staticmethod(_has_event_idempotency_key),
    )
    monkeypatch.setattr(goal_checkpoint_controller.GoalService, "get_goal", staticmethod(_get_goal))
    monkeypatch.setattr(
        goal_checkpoint_controller.ConversationService,
        "get_conversation_parts",
        staticmethod(_get_parts),
    )

    result = await checkpoint_active_goal_after_completed_run(
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
        evaluator_func=_evaluator,
    )

    assert result is None


async def test_checkpoint_after_run_best_effort_only_schedules_for_completed_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_checkpoint_jobs

    enqueue = AsyncMock(return_value="job_1")
    monkeypatch.setattr(goal_checkpoint_jobs, "enqueue_goal_checkpoint_after_run", enqueue)

    await checkpoint_active_goal_after_run_best_effort(
        conversation_id="conv_1",
        root_call_id="root_1",
        status="failed",
    )
    await checkpoint_active_goal_after_run_best_effort(
        conversation_id="conv_1",
        root_call_id="root_1",
        status="completed",
        goal_id="goal_1",
        expected_goal_version=2,
        user_id="auth0|user_1",
    )

    enqueue.assert_awaited_once_with(
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
        user_id="auth0|user_1",
    )


async def test_checkpoint_after_run_does_not_start_another_hidden_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = _snapshot()
    checkpoint = AsyncMock(return_value=GoalCheckpointRunResult("checkpointed", snapshot))
    monkeypatch.setattr(goal_checkpoint_controller, "checkpoint_active_goal_after_completed_run_result", checkpoint)

    await goal_checkpoint_controller._checkpoint_active_goal_after_run(
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
    )

    checkpoint.assert_awaited_once_with(
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
    )


async def test_checkpoint_after_run_best_effort_loads_goal_owner_when_user_id_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_checkpoint_jobs

    snapshot = _snapshot().model_copy(
        update={"goal": _snapshot().goal.model_copy(update={"created_by_user_id": "auth0|owner"})}
    )
    get_goal = AsyncMock(return_value=snapshot)
    enqueue = AsyncMock(return_value="job_1")
    monkeypatch.setattr(goal_checkpoint_controller.GoalService, "get_goal", get_goal)
    monkeypatch.setattr(goal_checkpoint_jobs, "enqueue_goal_checkpoint_after_run", enqueue)

    await checkpoint_active_goal_after_run_best_effort(
        conversation_id="conv_1",
        root_call_id="root_1",
        status="completed",
        goal_id="goal_1",
        expected_goal_version=2,
    )

    get_goal.assert_awaited_once_with("goal_1")
    enqueue.assert_awaited_once_with(
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
        user_id="auth0|owner",
    )


async def test_checkpoint_after_run_best_effort_swallows_schedule_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.services import goal_checkpoint_jobs

    enqueue = AsyncMock(side_effect=RuntimeError("database unavailable"))
    warning = Mock()
    monkeypatch.setattr(goal_checkpoint_jobs, "enqueue_goal_checkpoint_after_run", enqueue)
    monkeypatch.setattr(goal_checkpoint_controller.logger, "warning", warning)

    await checkpoint_active_goal_after_run_best_effort(
        conversation_id="conv_1",
        root_call_id="root_1",
        status="completed",
        goal_id="goal_1",
        expected_goal_version=2,
        user_id="auth0|owner",
    )

    enqueue.assert_awaited_once()
    warning.assert_called_once()
