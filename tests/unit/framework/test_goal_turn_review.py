from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from pydantic import ValidationError
import pytest

from framework.batch import processor
from framework.batch.job_store import RetryProcessingOutcome
from framework.database.base import ConversationPartData, ConversationPartType
from framework.goals.models import (
    GoalEventData,
    GoalRunData,
    GoalRunStatus,
    GoalSnapshot,
    GoalTurnReviewEvidence,
    GoalTurnReviewFinding,
)
from framework.llm.response_formats import validate_response_format
from framework.services import goal_turn_review
from framework.services.goal_turn_review import (
    GoalTurnReviewDecision,
    review_goal_after_run_best_effort,
    review_goal_turn,
    review_goal_turn_best_effort,
)
from tests.fixtures.batch_jobs import make_batch_job_ownership
from tests.fixtures.principals import set_full_context_fixture
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4-mini"}), tenant_id="tenant-a")


def _now() -> datetime:
    return datetime(2026, 6, 19, 12, 0, 0)


def _snapshot(*, status: str = "in_progress", version: int = 2) -> GoalSnapshot:
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Monitor the rollout",
            status=status,
            version=version,
            created_by_user_id="auth0|owner",
            extra_metadata={},
            created_at=_now(),
            updated_at=_now(),
        )
    )


def _part(
    part_id: str, part_type: ConversationPartType, content: str, *, call_id: str | None = None, seq: int = 1
) -> ConversationPartData:
    return ConversationPartData(
        conversation_id="conv_1",
        seq=seq,
        id=part_id,
        part_type=part_type,
        parent_call_id=None,
        extra_metadata={},
        content=content,
        call_id=call_id,
        tool_name=None,
        status=None,
        output_data=None,
        error_info=None,
    )


def _checkpoint_event(*, actor_id: str, to_status: GoalRunStatus, to_version: int) -> GoalEventData:
    return GoalEventData(
        id=f"event_{to_version}",
        goal_id="goal_1",
        conversation_id="conv_1",
        sequence=to_version,
        event_type="checkpointed",
        actor_type="agent",
        actor_id=actor_id,
        from_status="in_progress",
        to_status=to_status,
        from_version=to_version - 1,
        to_version=to_version,
        created_at=_now(),
    )


def _patch_review_inputs(monkeypatch: pytest.MonkeyPatch, snapshot: GoalSnapshot) -> None:
    monkeypatch.setattr(
        goal_turn_review.GoalService,
        "has_event_idempotency_key",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(goal_turn_review.GoalService, "get_goal", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(goal_turn_review.GoalService, "list_recent_events", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        goal_turn_review.ConversationService,
        "get_conversation_parts",
        AsyncMock(return_value=[_part("part_agent", "agent_text", "I will monitor the rollout.")]),
    )


async def test_consistent_turn_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = _snapshot()
    _patch_review_inputs(monkeypatch, snapshot)
    record_drift = AsyncMock()
    monkeypatch.setattr(goal_turn_review.GoalService, "record_drift_flag", record_drift)

    evaluator = AsyncMock(
        return_value=GoalTurnReviewDecision(
            drift_detected=False,
            summary="",
            findings=[],
        )
    )
    monkeypatch.setattr(goal_turn_review, "evaluate_goal_turn", evaluator)

    await review_goal_turn(
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
    )

    evaluator.assert_awaited_once()
    record_drift.assert_not_awaited()


@pytest.mark.parametrize("status", ["in_progress", "completed"])
async def test_review_accepts_checkpoint_written_by_the_reviewed_turn(
    monkeypatch: pytest.MonkeyPatch,
    status: GoalRunStatus,
) -> None:
    snapshot = _snapshot(status=status, version=3)
    _patch_review_inputs(monkeypatch, snapshot)
    monkeypatch.setattr(
        goal_turn_review.ConversationService,
        "get_conversation_parts",
        AsyncMock(
            return_value=[
                _part("part_agent", "agent_text", "I updated the goal.", call_id="root_1"),
                _part("part_tool", "tool_response", "", call_id="tool_checkpoint", seq=2),
            ]
        ),
    )
    monkeypatch.setattr(
        goal_turn_review.GoalService,
        "list_events_after_version",
        AsyncMock(return_value=[_checkpoint_event(actor_id="tool_checkpoint", to_status=status, to_version=3)]),
    )
    record_drift = AsyncMock()
    monkeypatch.setattr(goal_turn_review.GoalService, "record_drift_flag", record_drift)
    evaluator = AsyncMock(return_value=GoalTurnReviewDecision(drift_detected=False, summary="", findings=[]))
    monkeypatch.setattr(goal_turn_review, "evaluate_goal_turn", evaluator)

    await review_goal_turn(
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
    )

    evaluator.assert_awaited_once()
    record_drift.assert_not_awaited()


async def test_review_rejects_checkpoint_written_by_another_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = _snapshot(version=3)
    _patch_review_inputs(monkeypatch, snapshot)
    monkeypatch.setattr(
        goal_turn_review.GoalService,
        "list_events_after_version",
        AsyncMock(
            return_value=[_checkpoint_event(actor_id="tool_from_another_turn", to_status="in_progress", to_version=3)]
        ),
    )
    evaluator = AsyncMock()
    monkeypatch.setattr(goal_turn_review, "evaluate_goal_turn", evaluator)

    await review_goal_turn(
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
    )

    evaluator.assert_not_awaited()


async def test_review_rejects_terminal_goal_without_a_checkpoint_from_the_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _snapshot(status="completed")
    _patch_review_inputs(monkeypatch, snapshot)
    monkeypatch.setattr(goal_turn_review.GoalService, "list_events_after_version", AsyncMock(return_value=[]))
    evaluator = AsyncMock()
    monkeypatch.setattr(goal_turn_review, "evaluate_goal_turn", evaluator)

    await review_goal_turn(
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
    )

    evaluator.assert_not_awaited()


async def test_drift_appends_only_a_non_authoritative_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = _snapshot()
    _patch_review_inputs(monkeypatch, snapshot)
    record_drift = AsyncMock(return_value=snapshot)
    record_checkpoint = AsyncMock(side_effect=AssertionError("the judge cannot checkpoint goals"))
    monkeypatch.setattr(goal_turn_review.GoalService, "record_drift_flag", record_drift)
    monkeypatch.setattr(goal_turn_review.GoalService, "record_checkpoint", record_checkpoint)
    decision = GoalTurnReviewDecision(
        drift_detected=True,
        summary="The response promised monitoring without an active wait. Persist a durable wait before ending.",
        findings=[
            GoalTurnReviewFinding(
                inconsistency="The response promises monitoring, but no durable wait is armed.",
                recommendation="Persist a durable wait or reconsider the monitoring claim.",
                evidence=[
                    GoalTurnReviewEvidence(
                        source_type="conversation_part",
                        source_id="part_agent",
                    )
                ],
            )
        ],
    )
    monkeypatch.setattr(goal_turn_review, "evaluate_goal_turn", AsyncMock(return_value=decision))

    await review_goal_turn(
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
    )

    record_checkpoint.assert_not_awaited()
    record_drift.assert_awaited_once_with(
        "goal_1",
        expected_version=2,
        summary=decision.summary,
        findings=decision.findings,
        source_event_id="conversation_run:root_1",
        idempotency_key=goal_turn_review._review_idempotency_key("goal_1", "root_1"),
    )


def test_drift_decision_requires_grounded_findings() -> None:
    with pytest.raises(ValidationError, match="evidence"):
        GoalTurnReviewDecision(
            drift_detected=True,
            summary="The response contradicts durable state.",
            findings=[
                GoalTurnReviewFinding(
                    inconsistency="The response promises monitoring, but no durable wait is armed.",
                    recommendation="Persist a durable wait.",
                    evidence=[],
                )
            ],
        )


@pytest.mark.parametrize("drift_detected", [1, "true"])
def test_drift_decision_rejects_coerced_booleans(drift_detected: object) -> None:
    with pytest.raises(ValidationError, match="drift_detected"):
        GoalTurnReviewDecision.model_validate(
            {
                "drift_detected": drift_detected,
                "summary": "The response contradicts durable state.",
                "findings": [
                    {
                        "inconsistency": "No durable wait is armed.",
                        "recommendation": "Persist a durable wait.",
                        "evidence": [{"source_type": "conversation_part", "source_id": "part_agent"}],
                    }
                ],
            }
        )


def test_judge_response_format_is_a_valid_strict_schema() -> None:
    validate_response_format(goal_turn_review._decision_response_format())


async def test_review_rejects_evidence_outside_the_reviewed_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = _snapshot()
    _patch_review_inputs(monkeypatch, snapshot)
    record_drift = AsyncMock()
    monkeypatch.setattr(goal_turn_review.GoalService, "record_drift_flag", record_drift)
    decision = GoalTurnReviewDecision(
        drift_detected=True,
        summary="The response is inconsistent with durable state.",
        findings=[
            GoalTurnReviewFinding(
                inconsistency="The response cites evidence that does not exist.",
                recommendation="Use evidence from the reviewed turn.",
                evidence=[GoalTurnReviewEvidence(source_type="conversation_part", source_id="fabricated_part")],
            )
        ],
    )
    monkeypatch.setattr(goal_turn_review, "evaluate_goal_turn", AsyncMock(return_value=decision))

    with pytest.raises(ValueError, match="is not available for this turn"):
        await review_goal_turn(
            conversation_id="conv_1",
            root_call_id="root_1",
            goal_id="goal_1",
            expected_goal_version=2,
        )

    record_drift.assert_not_awaited()


async def test_evaluate_goal_turn_attributes_llm_usage_to_the_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    create_completion = AsyncMock(
        return_value=SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content='{"drift_detected":false,"summary":"","findings":[]}'))
            ]
        )
    )
    monkeypatch.setattr(
        goal_turn_review.ServiceRegistry,
        "get",
        lambda *_args: SimpleNamespace(create_chat_completion=create_completion),
    )

    await goal_turn_review.evaluate_goal_turn(
        _snapshot(),
        [goal_turn_review.GoalTurnReviewMessage(id="part_agent", role="assistant", content="Done.")],
        [],
        agent_id="agent_1",
    )

    context = create_completion.await_args.kwargs["context"]
    assert context.agent_id == "agent_1"
    assert context.conversation_id == "conv_1"


def test_review_evidence_redacts_tool_error_secrets() -> None:
    part = _part("part_tool", "tool_response", "")
    part.error_info = {
        "message": "Request failed",
        "details": {"authorization": "Bearer secret-token"},
    }

    content = goal_turn_review._execution_part_content(part)

    assert content is not None
    assert "secret-token" not in content
    assert "[REDACTED]" in content


async def test_direct_review_is_best_effort(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        goal_turn_review,
        "review_goal_turn",
        AsyncMock(side_effect=RuntimeError("judge unavailable")),
    )

    assert (
        await review_goal_turn_best_effort(
            conversation_id="conv_1",
            root_call_id="root_1",
            goal_id="goal_1",
            expected_goal_version=2,
        )
        is None
    )


async def test_off_mode_enqueues_no_review_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from framework.services import goal_turn_review_jobs

    enqueue = AsyncMock()
    monkeypatch.setattr(goal_turn_review, "GOAL_JUDGE_MODE", "off")
    monkeypatch.setattr(goal_turn_review_jobs, "enqueue_goal_turn_review", enqueue)

    await review_goal_after_run_best_effort(
        conversation_id="conv_1",
        root_call_id="root_1",
        status="completed",
        goal_id="goal_1",
        expected_goal_version=2,
        user_id="auth0|owner",
    )

    enqueue.assert_not_awaited()


async def test_completed_turn_schedules_a_durable_review_job(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.services import goal_turn_review_jobs

    create_job = AsyncMock()
    monkeypatch.setattr(goal_turn_review, "GOAL_JUDGE_MODE", "always")
    monkeypatch.setattr(goal_turn_review_jobs, "create_job", create_job)
    monkeypatch.setattr(goal_turn_review_jobs, "get_current_tenant", lambda: "tenant_1")
    set_full_context_fixture(None, "tenant_1", "auth0|owner")

    await review_goal_after_run_best_effort(
        conversation_id="conv_1",
        root_call_id="root_1",
        status="completed",
        goal_id="goal_1",
        expected_goal_version=2,
        user_id="auth0|owner",
        agent_id="agent_1",
    )

    create_job.assert_awaited_once()
    job_id, user_id, inputs, metadata = create_job.await_args.args
    assert job_id == goal_turn_review_jobs.goal_turn_review_job_id(goal_id="goal_1", root_call_id="root_1")
    assert user_id == "auth0|owner"
    assert inputs == []
    assert metadata.operation == "goal_turn_review"
    assert metadata.tenant_id == "tenant_1"
    assert metadata.config == {
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_1",
        "root_call_id": "root_1",
        "goal_id": "goal_1",
        "expected_goal_version": 2,
        "agent_id": "agent_1",
    }


async def test_review_job_completes_and_releases_its_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    heartbeat_stopped = False

    async def _heartbeat(*, stop_event: Any, **_kwargs: Any) -> None:
        nonlocal heartbeat_stopped
        await stop_event.wait()
        heartbeat_stopped = True

    ownership = make_batch_job_ownership("job_1")
    monkeypatch.setattr(processor, "mark_processing", AsyncMock(return_value=ownership))
    monkeypatch.setattr(processor, "_heartbeat_processing_lease", _heartbeat)
    monkeypatch.setattr(
        goal_turn_review,
        "review_goal_turn",
        AsyncMock(),
    )
    mark_completed = AsyncMock()
    monkeypatch.setattr(processor, "mark_completed", mark_completed)

    await processor.process_goal_turn_review_job(
        job_id="job_1",
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
        agent_id="agent_1",
    )

    mark_completed.assert_awaited_once_with(ownership)
    goal_turn_review.review_goal_turn.assert_awaited_once_with(
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
        agent_id="agent_1",
    )
    assert heartbeat_stopped is True


async def test_review_job_requeues_transient_failure_with_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    from config.settings import GOAL_BACKGROUND_JOB_MAX_ATTEMPTS

    ownership = make_batch_job_ownership("job_1")
    monkeypatch.setattr(processor, "mark_processing", AsyncMock(return_value=ownership))
    monkeypatch.setattr(processor, "_heartbeat_processing_lease", AsyncMock())
    monkeypatch.setattr(goal_turn_review, "review_goal_turn", AsyncMock(side_effect=RuntimeError("temporary")))
    retry = AsyncMock(return_value=RetryProcessingOutcome.REQUEUED)
    mark_failed = AsyncMock()
    monkeypatch.setattr(processor, "retry_processing_job", retry)
    monkeypatch.setattr(processor, "mark_failed", mark_failed)

    await processor.process_goal_turn_review_job(
        job_id="job_1",
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
        agent_id="agent_1",
    )

    retry.assert_awaited_once_with(
        ownership,
        "temporary",
        max_attempts=GOAL_BACKGROUND_JOB_MAX_ATTEMPTS,
        retry_backoff_seconds=30,
    )
    mark_failed.assert_not_awaited()


async def test_review_job_records_terminal_failure_after_retry_exhaustion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ownership = make_batch_job_ownership("job_1")
    monkeypatch.setattr(processor, "mark_processing", AsyncMock(return_value=ownership))
    monkeypatch.setattr(processor, "_heartbeat_processing_lease", AsyncMock())
    monkeypatch.setattr(goal_turn_review, "review_goal_turn", AsyncMock(side_effect=RuntimeError("persistent")))
    monkeypatch.setattr(
        processor,
        "retry_processing_job",
        AsyncMock(return_value=RetryProcessingOutcome.EXHAUSTED),
    )
    mark_failed = AsyncMock()
    monkeypatch.setattr(processor, "mark_failed", mark_failed)

    await processor.process_goal_turn_review_job(
        job_id="job_1",
        conversation_id="conv_1",
        root_call_id="root_1",
        goal_id="goal_1",
        expected_goal_version=2,
        agent_id="agent_1",
    )

    mark_failed.assert_awaited_once_with(ownership, "persistent")


def test_sample_mode_is_deterministic_and_tracks_the_configured_rate() -> None:
    first = [
        goal_turn_review._judge_selected(
            goal_id=f"goal_{index}",
            root_call_id=f"root_{index}",
            mode="sample",
            sample_rate=0.2,
        )
        for index in range(100)
    ]
    second = [
        goal_turn_review._judge_selected(
            goal_id=f"goal_{index}",
            root_call_id=f"root_{index}",
            mode="sample",
            sample_rate=0.2,
        )
        for index in range(100)
    ]

    assert first == second
    assert 15 <= sum(first) <= 25
