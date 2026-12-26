"""Descriptive sample uncertainty and paired question-level evidence; never run another model."""

from math import comb, log, sqrt
from typing import Literal

from pydantic import BaseModel, ConfigDict

from agentflow_core.evals.evaluation_lab import EvaluationLabRunLink
from agentflow_core.evals.regression import IncomparableRuns, ProductRunReceipt, product_scoring_receipt


class TrialCandidateSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_position: int
    passed: int
    samples: int
    mean_pass: float
    confidence_lower: float
    confidence_upper: float
    confidence_level: float = 0.95
    interval_method: Literal["question_hoeffding"] = "question_hoeffding"
    improved_questions: int
    regressed_questions: int
    tied_questions: int
    paired_sign_p: float
    significant_improvement: bool


class EvaluationTrialSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trials_per_question: int
    status: Literal["available", "incomplete", "incomparable"]
    question_count: int
    candidates: list[TrialCandidateSummary]


def trial_summary(run: ProductRunReceipt, link: EvaluationLabRunLink) -> EvaluationTrialSummary:
    """Retries replace their original sample; repetitions never inflate the sign test's question count."""
    return paired_trials(
        run,
        trials=link.trials_per_question,
        baseline_position=link.baseline_candidate_position,
        candidate_count=len(link.candidate_ids),
        comparisons=len(link.candidate_ids),
    )


def paired_trials(
    run: ProductRunReceipt, *, trials: int, baseline_position: int | None, candidate_count: int, comparisons: int
) -> EvaluationTrialSummary:
    k = trials
    result = EvaluationTrialSummary(
        trials_per_question=k, status="incomplete", question_count=len(run.questions) // k, candidates=[]
    )
    if run.status != "completed":
        return result
    try:
        if (
            baseline_position is None
            or len(run.questions) % k
            or sorted(q.position for q in run.questions) != list(range(len(run.questions)))
        ):
            raise IncomparableRuns("The repeated question layout is unavailable")
        baseline = product_scoring_receipt(run, candidate_position=baseline_position)
        question_groups = sorted(run.questions, key=lambda question: question.position)[::k]
        if len({tuple(turn["question"] for turn in question.turns) for question in question_groups}) != len(
            question_groups
        ):
            raise IncomparableRuns("Duplicate questions cannot establish independent paired evidence")
        for position in range(candidate_count):
            candidate = (
                baseline if position == baseline_position else product_scoring_receipt(run, candidate_position=position)
            )
            if len({(q.model_id, q.reasoning.model_dump_json()) for q in candidate.questions}) != 1:
                raise IncomparableRuns("The candidate configuration changed between trials")
            if (
                len(
                    {
                        (q.judge_model_id, q.judge_reasoning.model_dump_json(), q.judge_contract_sha256)
                        for q in [*baseline.questions, *candidate.questions]
                    }
                )
                != 1
            ):
                raise IncomparableRuns("The paired judge contract changed")
            improved = regressed = tied = 0
            for offset in range(0, len(candidate.questions), k):
                before = baseline.questions[offset : offset + k]
                after = candidate.questions[offset : offset + k]
                if len({q.reference_sha256 for q in [*before, *after]}) != 1:
                    raise IncomparableRuns("A repeated question's reference inputs changed")
                delta = sum(q.verdict == "pass" for q in after) - sum(q.verdict == "pass" for q in before)
                improved += delta > 0
                regressed += delta < 0
                tied += delta == 0
            n = len(candidate.questions)
            passed = sum(q.verdict == "pass" for q in candidate.questions)
            mean = passed / n
            # Each independent question contributes one bounded [0, 1] trial mean.
            # Hoeffding remains conservative at all-pass/all-fail boundaries and does not
            # pretend correlated repetitions are independent Bernoulli observations.
            half = sqrt(log(2 / 0.05) / (2 * len(question_groups)))
            different = improved + regressed
            p = min(
                1.0,
                comparisons * 2 * sum(comb(different, j) for j in range(min(improved, regressed) + 1)) / 2**different,
            )
            result.candidates.append(
                TrialCandidateSummary(
                    candidate_position=position,
                    passed=passed,
                    samples=n,
                    mean_pass=mean,
                    confidence_lower=max(0.0, mean - half),
                    confidence_upper=min(1.0, mean + half),
                    improved_questions=improved,
                    regressed_questions=regressed,
                    tied_questions=tied,
                    paired_sign_p=p,
                    significant_improvement=improved > regressed and p < 0.05,
                )
            )
    except IncomparableRuns:
        result.status = "incomparable"
        result.candidates = []
    else:
        result.status = "available"
    return result
