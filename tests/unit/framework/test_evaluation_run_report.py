from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from framework.services.evaluation_run_service import _AttemptMeasures, build_evaluation_run_report

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _judge(
    *,
    number: int,
    status: str,
    verdict: str | None = None,
    conversation_id: str | None = None,
    model_id: str = "openai/gpt-5.4-mini",
    reasoning: dict | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=f"judge-{uuid4().hex}",
        attempt_number=number,
        status=status,
        verdict={"verdict": verdict, "reason": "recorded"} if verdict else None,
        conversation_id=conversation_id,
        model_id=model_id,
        reasoning=reasoning if reasoning is not None else {"mode": "omitted"},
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


def _measures(
    run: SimpleNamespace, executions: dict[str, tuple[int, int, int, int, int]] | None = None
) -> dict[str, _AttemptMeasures]:
    """Settled zero spend for every attempt, with each conversation's (tokens, root ms, root rows, ms, rows)."""
    executions = executions or {}
    measures = {}
    for question in run.questions:
        for candidate in question.candidate_attempts:
            for attempt in (candidate, *candidate.judge_attempts):
                tokens, root_ms, root_rows, duration_ms, duration_rows = executions.get(
                    attempt.conversation_id, (0, 0, 0, 0, 0)
                )
                recorded = attempt.conversation_id is None or attempt.conversation_id in executions
                missing = None if recorded else "missing execution metrics"
                measures[attempt.id] = _AttemptMeasures(
                    conversation_id=attempt.conversation_id,
                    spend_gap=None,
                    settled_usd=Decimal(0),
                    metrics_gap=missing,
                    duration_gap=missing
                    or ("missing execution time" if attempt.conversation_id and not duration_rows else None),
                    total_tokens=tokens,
                    root_duration_ms=root_ms,
                    successful_root_duration_rows=root_rows,
                    execution_duration_ms=duration_ms,
                )
    return measures


def test_report_uses_original_slots_and_latest_rerun_verdicts() -> None:
    run = SimpleNamespace(
        id="run-1",
        status="completed",
        max_cost_usd=None,
        judge_model_id="openai/gpt-5.4-mini",
        judge_reasoning={"mode": "omitted"},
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
                            _judge(
                                number=2,
                                status="completed",
                                verdict="pass",
                                model_id="openai/gpt-5.4",
                                reasoning={"mode": "effort", "effort": "high"},
                            ),
                        ],
                    )
                ],
            ),
        ],
    )

    report = build_evaluation_run_report(run, _measures(run))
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
    assert report.judge.model_id == "openai/gpt-5.4-mini"
    assert [(judge.model_id, judge.reasoning.effort) for judge in report.scoring_judges] == [
        ("openai/gpt-5.4-mini", None),
        ("openai/gpt-5.4", "high"),
    ]


@pytest.mark.parametrize(
    ("failure_stage", "latest_status"),
    [(stage, status) for stage in ("candidate", "judge") for status in ("failed", "unknown", "pending", "running")]
    + [("judge", "not_run")],
)
def test_latest_unscored_attempt_cannot_reuse_an_old_pass(failure_stage: str, latest_status: str) -> None:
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
            status=latest_status,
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
                _judge(number=2, status=latest_status),
            ],
        )
    )
    run = SimpleNamespace(
        id="run-1",
        status="completed",
        max_cost_usd=None,
        judge_model_id="openai/gpt-5.4-mini",
        judge_reasoning={"mode": "omitted"},
        questions=[
            SimpleNamespace(
                id="question-1",
                position=0,
                candidate_attempts=[original, rerun] if failure_stage == "candidate" else [rerun],
            )
        ],
    )

    report = build_evaluation_run_report(run, _measures(run))
    candidate = report.candidates[0]

    assert candidate.planned_attempts == 1
    assert candidate.scored_attempts == 0
    assert candidate.passed_attempts == 0
    assert candidate.failed_attempts == 0
    assert candidate.conditional_accuracy.value is None
    assert report.scoring_judges == []
    if latest_status in {"pending", "running"}:
        assert candidate.planned_task_success.value is None
        assert candidate.scoring_coverage.value is None
    else:
        assert candidate.planned_task_success.value == 0
        assert candidate.planned_task_success.denominator == 1
        assert candidate.scoring_coverage.value == 0


def test_report_ignores_failed_call_duration_but_counts_its_tokens() -> None:
    run = SimpleNamespace(
        id="run-1",
        status="completed",
        max_cost_usd=None,
        judge_model_id="openai/gpt-5.4-mini",
        judge_reasoning={"mode": "omitted"},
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
        run, _measures(run, {"conversation-1": (100, 2_000, 1, 2_000, 1), "conversation-2": (20, 0, 0, 0, 0)})
    ).candidates[0]

    assert candidate.tokens.value == pytest.approx(60)
    assert candidate.tokens.unit == "tokens_per_candidate_execution"
    assert candidate.latency.value == pytest.approx(2)
    assert candidate.latency.denominator == 1


def test_total_time_includes_judges_questions_and_preserved_reruns() -> None:
    run = SimpleNamespace(
        id="run-1",
        status="completed",
        max_cost_usd=None,
        judge_model_id="openai/gpt-5.4-mini",
        judge_reasoning={"mode": "omitted"},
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
        "candidate-original-chat": (100, 1_000, 1, 1_000, 1),
        "judge-1": (20, 500, 1, 500, 1),
        "candidate-rerun-chat": (50, 2_000, 1, 2_000, 1),
        "judge-2": (30, 600, 1, 600, 1),
        "candidate-2-chat": (200, 3_000, 1, 3_000, 1),
        "judge-3": (10, 700, 1, 700, 1),
    }

    report = build_evaluation_run_report(run, _measures(run, execution_metrics))

    assert report.total_execution_time.value == pytest.approx(7.8)
    assert [question.total_execution_time.value for question in report.questions] == pytest.approx([4.1, 3.7])
