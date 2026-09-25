from __future__ import annotations

from types import SimpleNamespace

import pytest

from framework.services.evaluation_run_service import (
    _ExecutionMetricAggregate,
    build_evaluation_run_report,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _judge(*, number: int, status: str, verdict: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        attempt_number=number,
        status=status,
        verdict={"verdict": verdict, "reason": "recorded"} if verdict else None,
    )


def _attempt(
    *,
    attempt_id: str,
    question_id: str,
    number: int,
    status: str,
    conversation_id: str | None,
    judges: list[SimpleNamespace],
) -> SimpleNamespace:
    return SimpleNamespace(
        id=attempt_id,
        question_id=question_id,
        agent_id="agent-a",
        model_id="model-a",
        candidate_position=0,
        attempt_number=number,
        status=status,
        conversation_id=conversation_id,
        judge_attempts=judges,
    )


def test_report_uses_original_slots_and_latest_rerun_verdicts() -> None:
    run = SimpleNamespace(
        id="run-1",
        status="completed",
        questions=[
            SimpleNamespace(
                id="question-1",
                candidate_attempts=[
                    _attempt(
                        attempt_id="candidate-1-original",
                        question_id="question-1",
                        number=1,
                        status="completed",
                        conversation_id="conversation-original",
                        judges=[_judge(number=1, status="completed", verdict="pass")],
                    ),
                    _attempt(
                        attempt_id="candidate-1-rerun",
                        question_id="question-1",
                        number=2,
                        status="completed",
                        conversation_id="conversation-rerun",
                        judges=[_judge(number=1, status="completed", verdict="fail")],
                    ),
                ],
            ),
            SimpleNamespace(
                id="question-2",
                candidate_attempts=[
                    _attempt(
                        attempt_id="candidate-2",
                        question_id="question-2",
                        number=1,
                        status="completed",
                        conversation_id="conversation-2",
                        judges=[
                            _judge(number=1, status="completed", verdict="fail"),
                            _judge(number=2, status="completed", verdict="pass"),
                        ],
                    )
                ],
            ),
        ],
    )

    report = build_evaluation_run_report(run, {})
    candidate = report.candidates[0]

    assert report.planned_attempts == 2
    assert candidate.planned_attempts == 2
    assert candidate.eligible_attempts == 2
    assert candidate.scored_attempts == 2
    assert candidate.passed_attempts == 1
    assert candidate.failed_attempts == 1
    assert candidate.planned_task_success.value == 0.5
    assert candidate.conditional_accuracy.value == 0.5
    assert candidate.scoring_coverage.value == 1


def test_report_does_not_score_judge_or_candidate_failures_as_wrong_answers() -> None:
    run = SimpleNamespace(
        id="run-1",
        status="completed",
        questions=[
            SimpleNamespace(
                id="question-1",
                candidate_attempts=[
                    _attempt(
                        attempt_id="candidate-judge-failed",
                        question_id="question-1",
                        number=1,
                        status="completed",
                        conversation_id="conversation-1",
                        judges=[_judge(number=1, status="failed")],
                    )
                ],
            ),
            SimpleNamespace(
                id="question-2",
                candidate_attempts=[
                    _attempt(
                        attempt_id="candidate-not-run",
                        question_id="question-2",
                        number=1,
                        status="not_run",
                        conversation_id=None,
                        judges=[_judge(number=1, status="not_run")],
                    )
                ],
            ),
            SimpleNamespace(
                id="question-3",
                candidate_attempts=[
                    _attempt(
                        attempt_id="candidate-unknown",
                        question_id="question-3",
                        number=1,
                        status="unknown",
                        conversation_id=None,
                        judges=[_judge(number=1, status="not_run")],
                    )
                ],
            ),
        ],
    )

    candidate = build_evaluation_run_report(run, {}).candidates[0]

    assert candidate.eligible_attempts == 1
    assert candidate.scored_attempts == 0
    assert candidate.passed_attempts == 0
    assert candidate.failed_attempts == 0
    assert candidate.planned_task_success.status == "incomplete"
    assert candidate.planned_task_success.value is None
    assert candidate.conditional_accuracy.status == "unavailable"
    assert candidate.conditional_accuracy.value is None
    assert candidate.scoring_coverage.value == 0


def test_report_ignores_failed_call_duration_but_counts_its_spend() -> None:
    run = SimpleNamespace(
        id="run-1",
        status="completed",
        questions=[
            SimpleNamespace(
                id="question-1",
                candidate_attempts=[
                    _attempt(
                        attempt_id="attempt-1",
                        question_id="question-1",
                        number=1,
                        status="completed",
                        conversation_id="conversation-1",
                        judges=[_judge(number=1, status="completed", verdict="pass")],
                    ),
                    _attempt(
                        attempt_id="attempt-2",
                        question_id="question-1",
                        number=2,
                        status="failed",
                        conversation_id="conversation-2",
                        judges=[_judge(number=1, status="not_run")],
                    ),
                ],
            )
        ],
    )

    candidate = build_evaluation_run_report(
        run,
        {
            "conversation-1": _ExecutionMetricAggregate(
                total_cost=0.2,
                total_tokens=100,
                root_duration_ms=2_000,
                successful_root_duration_rows=1,
            ),
            "conversation-2": _ExecutionMetricAggregate(
                total_cost=0.1,
                total_tokens=20,
                root_duration_ms=0,
                successful_root_duration_rows=0,
            ),
        },
    ).candidates[0]

    assert candidate.cost.value == pytest.approx(0.15)
    assert candidate.tokens.value == pytest.approx(60)
    assert candidate.latency.value == pytest.approx(2)
    assert candidate.latency.denominator == 1
