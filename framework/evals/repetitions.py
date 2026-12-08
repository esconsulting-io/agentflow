"""First-attempt repetition statistics over the run's immutable adjacent question matrix.

Position = question_index * trials_per_question + repetition_index. Retries and re-judges
never become additional observations. No database or provider calls occur here.
"""

from collections.abc import Mapping
from math import log, sqrt
from statistics import mean, stdev
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from framework.services.evaluation_run_service import EvaluationAttemptMetrics


class Spread(BaseModel):
    model_config = ConfigDict(extra="forbid")

    samples: int
    mean: float | None
    sample_sd: float | None


def spread(values: list[float]) -> Spread:
    return Spread(
        samples=len(values), mean=mean(values) if values else None, sample_sd=stdev(values) if len(values) > 1 else None
    )


class QuestionRepetitionSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question_position: int
    candidate_position: int
    planned: int
    scored: int
    passed: int
    recovered: int
    cost: Spread
    latency: Spread


class CandidateRepetitionSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_position: int
    complete_repetitions: int
    accuracy: Spread
    cost: Spread
    latency: Spread
    confidence_lower: float | None
    confidence_upper: float | None
    confidence_level: float = 0.95
    interval_method: Literal["question_hoeffding"] = "question_hoeffding"


class RepetitionSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trials_per_question: int
    question_count: int
    questions: list[QuestionRepetitionSummary]
    candidates: list[CandidateRepetitionSummary]


def _score(attempt: Any) -> bool | None:
    if attempt.status != "completed":
        return None
    judge = next((j for j in attempt.judge_attempts if j.attempt_number == 1), None)
    if judge is None or judge.status != "completed" or judge.verdict is None:
        return None
    return judge.verdict["verdict"] == "pass"


def repetition_summary(run: Any, metrics: Mapping[str, "EvaluationAttemptMetrics"]) -> RepetitionSummary:
    k = run.trials_per_question
    questions = sorted(run.questions, key=lambda q: q.position)
    if len(questions) % k or [q.position for q in questions] != list(range(len(questions))):
        raise ValueError("Evaluation repetition layout is invalid")
    count = len(questions) // k
    positions = sorted({a.candidate_position for q in questions for a in q.candidate_attempts})
    result = RepetitionSummary(trials_per_question=k, question_count=count, questions=[], candidates=[])
    for position in positions:
        scores: dict[int, bool] = {}
        costs: dict[int, float] = {}
        latencies: dict[int, float] = {}
        for offset in range(0, len(questions), k):
            passed = scored = recovered = 0
            for question in questions[offset : offset + k]:
                attempts = [a for a in question.candidate_attempts if a.candidate_position == position]
                first = next((a for a in attempts if a.attempt_number == 1), None)
                if first is None:
                    continue
                verdict = _score(first)
                if verdict is not None:
                    scores[question.position] = verdict
                    scored += 1
                    passed += verdict
                latest = max(attempts, key=lambda a: a.attempt_number)
                latest_judge = max(latest.judge_attempts, key=lambda j: j.attempt_number, default=None)
                recovered += (
                    verdict is None
                    and latest.status == "completed"
                    and latest_judge is not None
                    and latest_judge.status == "completed"
                    and latest_judge.verdict is not None
                )
                measures = metrics[first.id]
                for measure, target in ((measures.cost, costs), (measures.execution_time, latencies)):
                    if measure.status == "available" and measure.value is not None:
                        target[question.position] = measure.value
            result.questions.append(
                QuestionRepetitionSummary(
                    question_position=offset // k,
                    candidate_position=position,
                    planned=k,
                    scored=scored,
                    passed=passed,
                    recovered=recovered,
                    cost=spread([costs[i] for i in range(offset, offset + k) if i in costs]),
                    latency=spread([latencies[i] for i in range(offset, offset + k) if i in latencies]),
                )
            )

        def suite_means(values: Mapping[int, float]) -> list[float]:
            return [
                mean(values[i] for i in range(t, len(questions), k))
                for t in range(k)
                if count and all(i in values for i in range(t, len(questions), k))
            ]

        accuracy = spread(suite_means(scores))
        # Confidence across independent questions, never the pooled repetition count.
        complete = len(scores) == len(questions) and count > 0
        half = sqrt(log(40) / (2 * count)) if complete else None
        result.candidates.append(
            CandidateRepetitionSummary(
                candidate_position=position,
                complete_repetitions=accuracy.samples,
                accuracy=accuracy,
                cost=spread(suite_means(costs)),
                latency=spread(suite_means(latencies)),
                confidence_lower=max(0, mean(list(scores.values())) - half) if half is not None else None,
                confidence_upper=min(1, mean(list(scores.values())) + half) if half is not None else None,
            )
        )
    return result
