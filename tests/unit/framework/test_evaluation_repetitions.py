"""Protect repeated-sample identity, incomplete coverage and recovery semantics."""

from types import SimpleNamespace as NS

import pytest

from agentflow_core.evals.repetitions import repetition_summary


def matrix(outcomes, k=3):
    questions, metrics = [], {}
    for position, outcome in enumerate(outcomes):
        key = str(position)
        judge = NS(
            attempt_number=1,
            status="completed" if outcome is not None else "failed",
            verdict={"verdict": "pass" if outcome else "fail"} if outcome is not None else None,
        )
        attempt = NS(id=key, candidate_position=0, attempt_number=1, status="completed", judge_attempts=[judge])
        questions.append(NS(position=position, candidate_attempts=[attempt]))
        metrics[key] = NS(
            cost=NS(status="available", value=position + 1), execution_time=NS(status="available", value=position + 1)
        )
    return NS(trials_per_question=k, questions=questions), metrics


def test_suite_spread_uses_repetition_accuracies_not_pooled_binary_scores():
    run, metrics = matrix([True, True, False, False, True, False])
    result = repetition_summary(run, metrics)
    candidate = result.candidates[0]
    assert result.question_count == 2
    assert [q.passed for q in result.questions] == [2, 1]
    assert candidate.accuracy.samples == 3
    assert candidate.accuracy.mean == 0.5
    assert candidate.accuracy.sample_sd == 0.5
    assert candidate.cost.mean == 3.5
    assert candidate.cost.sample_sd == 1


def test_recovery_cannot_fill_first_attempt_gap_or_add_samples():
    run, metrics = matrix([True, None, False])
    first = run.questions[1].candidate_attempts[0]
    first.judge_attempts.append(NS(attempt_number=2, status="completed", verdict={"verdict": "pass"}))
    result = repetition_summary(run, metrics)
    assert result.questions[0].recovered == 1
    assert result.questions[0].scored == 2
    assert result.candidates[0].accuracy.samples == 2
    assert result.candidates[0].confidence_lower is None
    assert result.candidates[0].confidence_upper is None


def test_single_repetition_has_no_sd_and_missing_metrics_stay_missing():
    run, metrics = matrix([True, False], k=1)
    metrics["0"].cost.status = "partial"
    candidate = repetition_summary(run, metrics).candidates[0]
    assert candidate.accuracy.mean == 0.5
    assert candidate.accuracy.sample_sd is None
    assert candidate.cost.mean is None
    assert candidate.cost.samples == 0


def test_layout_corruption_is_visible():
    run, metrics = matrix([True, False])
    with pytest.raises(ValueError, match="layout"):
        repetition_summary(run, metrics)


def test_confidence_never_counts_repetitions_as_independent_questions():
    single, single_metrics = matrix([True] * 30, k=1)
    repeated, repeated_metrics = matrix([True] * 90)
    one = repetition_summary(single, single_metrics).candidates[0]
    three = repetition_summary(repeated, repeated_metrics).candidates[0]
    assert three.confidence_lower == one.confidence_lower
    assert three.confidence_upper == one.confidence_upper
    assert three.accuracy.sample_sd == 0
    assert one.accuracy.sample_sd is None


def test_retries_and_rejudges_preserve_original_samples_across_candidates_and_ordering():
    run, metrics = matrix([False, True, None])
    other, other_metrics = matrix([False, False, False])
    for question, second in zip(run.questions, other.questions, strict=True):
        attempt = second.candidate_attempts[0]
        old_id = attempt.id
        attempt.id = f"other-{old_id}"
        attempt.candidate_position = 1
        metrics[attempt.id] = other_metrics[old_id]
        question.candidate_attempts.insert(0, attempt)
    original = run.questions[0].candidate_attempts[1]
    original.judge_attempts.insert(0, NS(attempt_number=2, status="completed", verdict={"verdict": "pass"}))
    for index in (0, 2):
        run.questions[index].candidate_attempts.insert(
            0,
            NS(
                id=f"retry-{index}",
                candidate_position=0,
                attempt_number=2,
                status="completed",
                judge_attempts=[NS(attempt_number=1, status="completed", verdict={"verdict": "pass"})],
            ),
        )
        metrics[f"retry-{index}"] = NS(
            cost=NS(status="available", value=100), execution_time=NS(status="available", value=100)
        )
    metrics["0"].cost.status = "partial"
    run.questions.reverse()
    result = repetition_summary(run, metrics)
    first, second = result.candidates
    assert first.accuracy.samples == 2
    assert first.accuracy.mean == 0.5
    assert first.accuracy.sample_sd == pytest.approx(2**-0.5)
    assert first.cost.samples == 2
    assert first.cost.mean == 2.5
    assert first.confidence_lower is None
    assert second.accuracy.mean == 0
    assert second.accuracy.sample_sd == 0
    assert [(q.passed, q.scored, q.recovered) for q in result.questions] == [(1, 2, 1), (0, 3, 0)]
