"""How a run's report scores a candidate: its latest attempt at each question slot and the verdict that counts."""

from collections.abc import Iterable
from typing import Literal

from agentflow_core.database.migration_models import (
    EvaluationCandidateAttempt,
    EvaluationJudgeAttempt,
    EvaluationQuestion,
    EvaluationRun,
)


def scoring_verdict(
    attempt: EvaluationCandidateAttempt,
) -> tuple[EvaluationJudgeAttempt, Literal["pass", "fail"]] | None:
    """The judge attempt and the pass or fail verdict that score a candidate attempt; None while it is unscored."""
    judge = max(attempt.judge_attempts, key=lambda item: item.attempt_number, default=None)
    if attempt.status != "completed" or judge is None or judge.status != "completed" or not judge.verdict:
        return None
    verdict = judge.verdict.get("verdict")
    if verdict == "pass" or verdict == "fail":
        return judge, verdict
    return None


def latest_slot_attempts(
    questions: Iterable[EvaluationQuestion], candidate_position: int
) -> list[tuple[EvaluationQuestion, EvaluationCandidateAttempt]]:
    """The candidate's latest attempt at every question slot it has one for, in question order."""
    slots = []
    for question in questions:
        attempts = [
            attempt for attempt in question.candidate_attempts if attempt.candidate_position == candidate_position
        ]
        if attempts:
            slots.append((question, max(attempts, key=lambda item: item.attempt_number)))
    return slots


def latest_judged_attempt(
    question: EvaluationQuestion, candidate_position: int
) -> tuple[EvaluationCandidateAttempt | None, EvaluationJudgeAttempt | None]:
    """The candidate's latest attempt at ``question`` and that attempt's latest judge attempt."""
    attempts = [attempt for attempt in question.candidate_attempts if attempt.candidate_position == candidate_position]
    attempt = max(attempts, key=lambda item: item.attempt_number, default=None)
    if attempt is None:
        return None, None
    return attempt, max(attempt.judge_attempts, key=lambda item: item.attempt_number, default=None)


def candidate_slot_verdicts(
    run: EvaluationRun, candidate_position: int
) -> list[tuple[EvaluationQuestion, Literal["pass", "fail"] | None]]:
    """The verdict scoring the candidate's latest attempt at each question slot of a loaded run, as the run report
    counts it; None for an unscored slot."""
    verdicts: list[tuple[EvaluationQuestion, Literal["pass", "fail"] | None]] = []
    for question, attempt in latest_slot_attempts(run.questions, candidate_position):
        scoring = scoring_verdict(attempt)
        verdicts.append((question, None if scoring is None else scoring[1]))
    return verdicts
