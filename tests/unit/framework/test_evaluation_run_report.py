from __future__ import annotations

from types import SimpleNamespace

import pytest

from framework.services.evaluation_run_service import (
    _ExecutionMetricAggregate,
    build_evaluation_run_report,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _judge(
    *,
    number: int,
    status: str,
    verdict: str | None = None,
    conversation_id: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        attempt_number=number,
        status=status,
        verdict={"verdict": verdict, "reason": "recorded"} if verdict else None,
        conversation_id=conversation_id,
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
        reasoning={"mode": "effort", "effort": "high"},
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
        max_cost_usd=None,
        questions=[
            SimpleNamespace(
                id="question-1",
                position=0,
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
                position=1,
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

    assert candidate.reasoning.mode == "effort"
    assert candidate.reasoning.effort == "high"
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
        max_cost_usd=None,
        questions=[
            SimpleNamespace(
                id="question-1",
                position=0,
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
                position=1,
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
                position=2,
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


@pytest.mark.parametrize("failure_stage", ["candidate", "judge"])
def test_failed_rerun_does_not_erase_last_eligible_verdict(failure_stage: str) -> None:
    original = _attempt(
        attempt_id="candidate-original",
        question_id="question-1",
        number=1,
        status="completed",
        conversation_id="conversation-original",
        judges=[_judge(number=1, status="completed", verdict="pass")],
    )
    rerun = (
        _attempt(
            attempt_id="candidate-rerun",
            question_id="question-1",
            number=2,
            status="failed",
            conversation_id="conversation-rerun",
            judges=[_judge(number=1, status="not_run")],
        )
        if failure_stage == "candidate"
        else _attempt(
            attempt_id="candidate-original",
            question_id="question-1",
            number=1,
            status="completed",
            conversation_id="conversation-original",
            judges=[
                _judge(number=1, status="completed", verdict="pass"),
                _judge(number=2, status="failed"),
            ],
        )
    )
    run = SimpleNamespace(
        id="run-1",
        status="completed",
        max_cost_usd=None,
        questions=[
            SimpleNamespace(
                id="question-1",
                position=0,
                candidate_attempts=[original, rerun] if failure_stage == "candidate" else [rerun],
            )
        ],
    )

    candidate = build_evaluation_run_report(run, {}).candidates[0]

    assert candidate.scored_attempts == 1
    assert candidate.passed_attempts == 1
    assert candidate.failed_attempts == 0
    assert candidate.conditional_accuracy.value == 1
    assert candidate.planned_task_success.value == 1
    assert candidate.scoring_coverage.value == 1


def test_report_ignores_failed_call_duration_but_counts_its_spend() -> None:
    run = SimpleNamespace(
        id="run-1",
        status="completed",
        max_cost_usd=None,
        questions=[
            SimpleNamespace(
                id="question-1",
                position=0,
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
                execution_duration_ms=2_000,
                execution_duration_rows=1,
            ),
            "conversation-2": _ExecutionMetricAggregate(
                total_cost=0.1,
                total_tokens=20,
                root_duration_ms=0,
                successful_root_duration_rows=0,
                execution_duration_ms=0,
                execution_duration_rows=0,
            ),
        },
    ).candidates[0]

    assert candidate.cost.value == pytest.approx(0.15)
    assert candidate.cost.unit == "usd_per_candidate_execution"
    assert candidate.cost.denominator == 2
    assert candidate.tokens.value == pytest.approx(60)
    assert candidate.tokens.unit == "tokens_per_candidate_execution"
    assert candidate.latency.value == pytest.approx(2)
    assert candidate.latency.denominator == 1


def test_unknown_candidate_spend_makes_cost_and_tokens_incomplete() -> None:
    run = SimpleNamespace(
        id="run-1",
        status="completed",
        max_cost_usd=None,
        questions=[
            SimpleNamespace(
                id="question-1",
                position=0,
                candidate_attempts=[
                    _attempt(
                        attempt_id="known-attempt",
                        question_id="question-1",
                        number=1,
                        status="completed",
                        conversation_id="known-conversation",
                        judges=[_judge(number=1, status="completed", verdict="pass")],
                    )
                ],
            ),
            SimpleNamespace(
                id="question-2",
                position=1,
                candidate_attempts=[
                    _attempt(
                        attempt_id="unknown-attempt",
                        question_id="question-2",
                        number=1,
                        status="unknown",
                        conversation_id=None,
                        judges=[_judge(number=1, status="not_run")],
                    )
                ],
            ),
        ],
    )

    candidate = build_evaluation_run_report(
        run,
        {
            "known-conversation": _ExecutionMetricAggregate(
                total_cost=0.2,
                total_tokens=100,
                root_duration_ms=2_000,
                successful_root_duration_rows=1,
                execution_duration_ms=2_000,
                execution_duration_rows=1,
            )
        },
    ).candidates[0]

    assert candidate.conditional_accuracy.value == 1
    assert candidate.scoring_coverage.value == 0.5
    assert candidate.cost.status == "incomplete"
    assert candidate.cost.value is None
    assert candidate.tokens.status == "incomplete"
    assert candidate.tokens.value is None


def test_total_spend_and_time_include_judges_questions_and_preserved_reruns() -> None:
    run = SimpleNamespace(
        id="run-1",
        status="completed",
        max_cost_usd=None,
        questions=[
            SimpleNamespace(
                id="question-1",
                position=0,
                candidate_attempts=[
                    _attempt(
                        attempt_id="candidate-original",
                        question_id="question-1",
                        number=1,
                        status="completed",
                        conversation_id="candidate-original-chat",
                        judges=[_judge(number=1, status="completed", verdict="pass", conversation_id="judge-1")],
                    ),
                    _attempt(
                        attempt_id="candidate-rerun",
                        question_id="question-1",
                        number=2,
                        status="completed",
                        conversation_id="candidate-rerun-chat",
                        judges=[_judge(number=1, status="completed", verdict="pass", conversation_id="judge-2")],
                    ),
                ],
            ),
            SimpleNamespace(
                id="question-2",
                position=1,
                candidate_attempts=[
                    _attempt(
                        attempt_id="candidate-2",
                        question_id="question-2",
                        number=1,
                        status="completed",
                        conversation_id="candidate-2-chat",
                        judges=[_judge(number=1, status="completed", verdict="fail", conversation_id="judge-3")],
                    )
                ],
            ),
        ],
    )
    execution_metrics = {
        "candidate-original-chat": _ExecutionMetricAggregate(0.10, 100, 1_000, 1, 1_000, 1),
        "judge-1": _ExecutionMetricAggregate(0.02, 20, 500, 1, 500, 1),
        "candidate-rerun-chat": _ExecutionMetricAggregate(0.05, 50, 2_000, 1, 2_000, 1),
        "judge-2": _ExecutionMetricAggregate(0.03, 30, 600, 1, 600, 1),
        "candidate-2-chat": _ExecutionMetricAggregate(0.20, 200, 3_000, 1, 3_000, 1),
        "judge-3": _ExecutionMetricAggregate(0.01, 10, 700, 1, 700, 1),
    }

    report = build_evaluation_run_report(run, execution_metrics)

    assert report.total_cost.value == pytest.approx(0.41)
    assert report.total_cost.unit == "usd_total"
    assert report.total_execution_time.value == pytest.approx(7.8)
    assert [question.total_cost.value for question in report.questions] == pytest.approx([0.20, 0.21])
    assert [question.total_execution_time.value for question in report.questions] == pytest.approx([4.1, 3.7])


def test_total_metrics_are_incomplete_when_a_conversation_metric_is_missing() -> None:
    run = SimpleNamespace(
        id="run-1",
        status="completed",
        max_cost_usd=None,
        questions=[
            SimpleNamespace(
                id="question-1",
                position=0,
                candidate_attempts=[
                    _attempt(
                        attempt_id="candidate-1",
                        question_id="question-1",
                        number=1,
                        status="completed",
                        conversation_id="candidate-chat",
                        judges=[_judge(number=1, status="failed", conversation_id="judge-chat")],
                    )
                ],
            )
        ],
    )

    report = build_evaluation_run_report(
        run,
        {"candidate-chat": _ExecutionMetricAggregate(0.1, 10, 1_000, 1, 1_000, 1)},
    )

    assert report.total_cost.status == "incomplete"
    assert report.total_cost.value is None
    assert report.questions[0].total_execution_time.status == "incomplete"
    assert report.questions[0].total_execution_time.value is None
