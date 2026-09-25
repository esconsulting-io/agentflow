from __future__ import annotations

from types import SimpleNamespace

import pytest

from framework.services.evaluation_run_service import (
    _ExecutionMetricAggregate,
    build_evaluation_run_report,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _attempt(
    *,
    attempt_id: str,
    question_id: str,
    model_id: str,
    status: str,
    conversation_id: str | None,
    verdict: str | None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=attempt_id,
        question_id=question_id,
        agent_id="agent-a",
        model_id=model_id,
        candidate_position=0 if model_id == "model-a" else 1,
        status=status,
        conversation_id=conversation_id,
        judge_attempts=[
            SimpleNamespace(
                status="completed" if verdict is not None else "failed",
                verdict={"verdict": verdict, "reason": "recorded"} if verdict is not None else None,
            )
        ],
    )


def test_report_preserves_quality_denominators_and_marks_missing_metrics() -> None:
    run = SimpleNamespace(
        id="run-1",
        status="completed",
        questions=[
            SimpleNamespace(
                candidate_attempts=[
                    _attempt(
                        attempt_id="attempt-a-1",
                        question_id="question-1",
                        model_id="model-a",
                        status="completed",
                        conversation_id="conversation-a-1",
                        verdict="pass",
                    ),
                    _attempt(
                        attempt_id="attempt-b-1",
                        question_id="question-1",
                        model_id="model-b",
                        status="completed",
                        conversation_id="conversation-b-1",
                        verdict="fail",
                    ),
                ]
            ),
            SimpleNamespace(
                candidate_attempts=[
                    _attempt(
                        attempt_id="attempt-a-2",
                        question_id="question-2",
                        model_id="model-a",
                        status="failed",
                        conversation_id=None,
                        verdict=None,
                    ),
                    _attempt(
                        attempt_id="attempt-b-2",
                        question_id="question-2",
                        model_id="model-b",
                        status="completed",
                        conversation_id="conversation-b-2",
                        verdict="pass",
                    ),
                ]
            ),
        ],
    )

    report = build_evaluation_run_report(
        run,
        {
            "conversation-a-1": _ExecutionMetricAggregate(
                total_cost=0.4,
                total_tokens=100,
                root_duration_ms=2_000,
                successful_root_duration_rows=1,
            ),
            "conversation-b-1": _ExecutionMetricAggregate(
                total_cost=0.2,
                total_tokens=50,
                root_duration_ms=1_000,
                successful_root_duration_rows=1,
            ),
            "conversation-b-2": _ExecutionMetricAggregate(
                total_cost=0.6,
                total_tokens=150,
                root_duration_ms=3_000,
                successful_root_duration_rows=1,
            ),
        },
    )

    model_a, model_b = report.candidates
    assert (report.planned_attempts, report.eligible_attempts) == (4, 4)
    assert model_a.planned_task_success.value == 0.5
    assert model_a.planned_task_success.denominator == 2
    assert model_a.conditional_accuracy.value == 1.0
    assert model_a.scoring_coverage.value == 0.5
    assert model_a.cost.status == "incomplete"
    assert model_a.cost.value is None
    assert model_a.latency.status == "incomplete"

    assert model_b.planned_task_success.value == 0.5
    assert model_b.conditional_accuracy.value == 0.5
    assert model_b.scoring_coverage.value == 1.0
    assert model_b.cost.value == pytest.approx(0.4)
    assert model_b.tokens.value == pytest.approx(100)
    assert model_b.latency.value == pytest.approx(2.0)


def test_report_does_not_score_pending_attempts_as_successful() -> None:
    run = SimpleNamespace(
        id="run-1",
        status="running",
        questions=[
            SimpleNamespace(
                candidate_attempts=[
                    _attempt(
                        attempt_id="attempt-1",
                        question_id="question-1",
                        model_id="model-a",
                        status="completed",
                        conversation_id="conversation-1",
                        verdict="pass",
                    ),
                    _attempt(
                        attempt_id="attempt-2",
                        question_id="question-2",
                        model_id="model-a",
                        status="running",
                        conversation_id=None,
                        verdict=None,
                    ),
                ]
            )
        ],
    )

    report = build_evaluation_run_report(
        run,
        {
            "conversation-1": _ExecutionMetricAggregate(
                total_cost=0.1,
                total_tokens=20,
                root_duration_ms=1_000,
                successful_root_duration_rows=1,
            )
        },
    )

    candidate = report.candidates[0]
    assert candidate.planned_task_success.status == "incomplete"
    assert candidate.planned_task_success.value is None
    assert candidate.planned_task_success.denominator == 2
    assert candidate.scoring_coverage.status == "incomplete"
    assert candidate.cost.status == "incomplete"
