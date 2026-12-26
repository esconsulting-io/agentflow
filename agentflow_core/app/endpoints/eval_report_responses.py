"""HTTP response models for evaluation run reports and report metrics."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from agentflow_core.app.endpoints.eval_request_models import (
    EvaluationBudgetLimitResponse,
    EvaluationJudgeResponse,
    EvaluationRunBudgetResponse,
)
from agentflow_core.budget.funder_admission import AdmissionLimit
from agentflow_core.evals.candidate_verdicts import scoring_verdict
from agentflow_core.evals.run_models import (
    EvaluationCandidateReport,
    EvaluationModelConfig,
    EvaluationReportMetric,
    EvaluationReportMetricStatus,
    EvaluationReportMetricUnit,
    EvaluationRunReport,
)
from agentflow_core.evals.run_status import EvaluationRunStatus
from agentflow_core.evaluation_runs.reports import latest_candidate_attempts
from agentflow_core.llm.reasoning import ReasoningConfig, reasoning_in_use


class EvaluationReportMetricResponse(BaseModel):
    """One report value and the attempts it covers.

    ``partial`` means some attempts have no known measure: ``value`` aggregates the ``covered_attempts`` only (never
    a hold or an estimate for the others) and ``reason`` counts the rest by cause. ``incomplete`` means no covered
    attempt executed, so ``value`` is null.
    """

    model_config = ConfigDict(extra="forbid")

    value: float | None
    unit: EvaluationReportMetricUnit
    status: EvaluationReportMetricStatus
    numerator: float | None
    denominator: int | None
    covered_attempts: int = Field(
        description="Attempts whose measure is known and included in value; judged attempts for judge metrics."
    )
    total_attempts: int = Field(description="Attempts the metric is about, covered or not.")
    provenance: Literal["judge_verdicts", "execution_metrics", "usage_ledger"]
    reason: str | None


class EvaluationAttemptFailureResponse(BaseModel):
    """An answer the judge failed."""

    question_id: str
    scenario_id: str | None = Field(description="The question's own id, the same in every run that asks it.")
    reason: str = Field(description="Why the judge failed the answer.")


class VerdictComparison(BaseModel):
    false_passes: int = 0
    false_failures: int = 0
    paired: int = 0
    improved: int = 0
    regressed: int = 0
    repeated: int = 0
    inconsistent: int = 0


def compare_verdicts(run: Any, executions: dict[int, list[Any]]) -> dict[int, VerdictComparison]:
    if not run.questions or not all(q.turns[0].get("reviewed_turn_count") for q in run.questions):
        return {}
    questions = {q.id: q for q in run.questions}
    matches = {
        position: {
            a.question_id: score[1] == "pass"
            for a in attempts
            if (score := scoring_verdict(a)) is not None
            and score[0].verdict is not None
            and score[0].verdict.get("method") == "verdict_match"
        }
        for position, attempts in executions.items()
    }
    result = {}
    baseline = matches.get(0, {})
    for position, scores in matches.items():
        false_passes = false_failures = paired = improved = regressed = repeated = inconsistent = 0
        groups: dict[int, list[bool]] = {}
        for key, agrees in scores.items():
            question = questions[key]
            groups.setdefault(question.position // run.trials_per_question, []).append(agrees)
            if not agrees:
                if question.turns[0]["expected_answer"] == "pass":
                    false_failures += 1
                else:
                    false_passes += 1
            if position != 0 and key in baseline:
                paired += 1
                improved += int(agrees and not baseline[key])
                regressed += int(not agrees and baseline[key])
        for values in groups.values():
            if len(values) == run.trials_per_question and len(values) > 1:
                repeated += 1
                inconsistent += int(len(set(values)) > 1)
        result[position] = VerdictComparison(
            false_passes=false_passes,
            false_failures=false_failures,
            paired=paired,
            improved=improved,
            regressed=regressed,
            repeated=repeated,
            inconsistent=inconsistent,
        )
    return result


class MatchedResults(BaseModel):
    """Only latest slots with a completed verdict for every configuration."""

    scored: int
    passed: int
    excluded: int
    false_passes: int | None = None
    false_failures: int | None = None


def matched_results(run: Any, executions: dict[int, list[Any]]) -> dict[int, MatchedResults]:
    scores = {
        position: {a.question_id: score[1] for a in attempts if (score := scoring_verdict(a)) is not None}
        for position, attempts in executions.items()
    }
    common = set.intersection(*(set(items) for items in scores.values())) if scores else set()
    reviews = {q.id: q.turns[0]["expected_answer"] for q in run.questions if q.turns[0].get("reviewed_turn_count")}
    results = {}
    for position, verdicts in scores.items():
        misses = {key for key in common if verdicts[key] == "fail"}
        results[position] = MatchedResults(
            scored=len(common),
            passed=len(common) - len(misses),
            excluded=len(run.questions) - len(common),
            false_passes=sum(reviews[key] == "fail" for key in misses) if len(reviews) == len(run.questions) else None,
            false_failures=sum(reviews[key] == "pass" for key in misses)
            if len(reviews) == len(run.questions)
            else None,
        )
    return results


class EvaluationCandidateReportResponse(BaseModel):
    matched: MatchedResults
    verdict_comparison: VerdictComparison | None = Field(default=None, exclude_if=lambda v: v is None)
    model_config = ConfigDict(extra="forbid")

    candidate_position: int
    label: str | None = Field(description="The experiment's name as launched; null when it was launched unnamed.")
    agent_id: str
    model_id: str | None
    reasoning: ReasoningConfig = Field(description="The reasoning the candidate requested, as stored.")
    reasoning_in_use: ReasoningConfig = Field(
        description="The reasoning the model ran with: an enabled or omitted request named by the effort it used."
    )
    planned_attempts: int
    eligible_attempts: int
    scored_attempts: int
    passed_attempts: int
    failed_attempts: int
    execution_errors: dict[str, int] = Field(
        description="Planned attempts whose latest execution did not complete, counted by error category."
    )
    judge_errors: dict[str, int] = Field(
        description="Planned attempts whose latest judging did not complete, counted by error category."
    )
    failures: list[EvaluationAttemptFailureResponse] = Field(
        description="Every planned attempt whose latest verdict is fail, in question order."
    )
    planned_task_success: EvaluationReportMetricResponse
    conditional_accuracy: EvaluationReportMetricResponse
    scoring_coverage: EvaluationReportMetricResponse
    cost: EvaluationReportMetricResponse
    latency: EvaluationReportMetricResponse
    tokens: EvaluationReportMetricResponse


class EvaluationQuestionTrialResponse(BaseModel):
    """Which question one row of a run's question matrix asks, and which of its trials the row is."""

    position: int = Field(description="The row's place among every question and trial of the run.")
    question_position: int = Field(description="The question, counted from 0; every trial of a question shares it.")
    trial_number: int = Field(description="This trial of the question, counted from 1.")
    scenario_id: str | None = Field(description="The question's own id, the same in every run that asks it.")


class EvaluationQuestionReportResponse(EvaluationQuestionTrialResponse):
    model_config = ConfigDict(extra="forbid")

    question_id: str
    total_cost: EvaluationReportMetricResponse
    total_execution_time: EvaluationReportMetricResponse


class EvaluationRunReportResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    status: EvaluationRunStatus
    question_count: int = Field(description="Distinct questions the run asks.")
    trials_per_question: int = Field(
        description="Times each candidate answers every question; questions holds one entry per question and trial."
    )
    planned_attempts: int
    eligible_attempts: int
    total_cost: EvaluationReportMetricResponse
    max_cost_usd: Decimal | None
    judge: EvaluationJudgeResponse
    scoring_judges: list[EvaluationJudgeResponse]
    run_budget: EvaluationRunBudgetResponse | None
    total_execution_time: EvaluationReportMetricResponse
    questions: list[EvaluationQuestionReportResponse]
    candidates: list[EvaluationCandidateReportResponse]


def question_trial(question: Any, trials_per_question: int) -> EvaluationQuestionTrialResponse:
    question_position, repetition = divmod(question.position, trials_per_question)
    return EvaluationQuestionTrialResponse(
        position=question.position,
        question_position=question_position,
        trial_number=repetition + 1,
        scenario_id=question.scenario_id,
    )


def evaluation_judge_response(judge: EvaluationModelConfig) -> EvaluationJudgeResponse:
    return EvaluationJudgeResponse(model_id=judge.model_id, reasoning=judge.reasoning)


def evaluation_report_metric_response(metric: EvaluationReportMetric) -> EvaluationReportMetricResponse:
    return EvaluationReportMetricResponse(
        value=metric.value,
        unit=metric.unit,
        status=metric.status,
        numerator=metric.numerator,
        denominator=metric.denominator,
        covered_attempts=metric.covered_attempts,
        total_attempts=metric.total_attempts,
        provenance=metric.provenance,
        reason=metric.reason,
    )


def budget_limit_response(limit: AdmissionLimit) -> EvaluationBudgetLimitResponse:
    return EvaluationBudgetLimitResponse(
        cap_usd=limit.cap_usd,
        settled_usd=limit.settled_usd,
        held_usd=limit.held_usd,
        remaining_usd=limit.remaining_usd,
    )


def _errors_by_category(attempts: list[Any]) -> dict[str, int]:
    return dict(
        Counter(
            attempt.error_category or "uncategorized" for attempt in attempts if attempt.status in {"failed", "unknown"}
        )
    )


def _reasoning_in_use(candidate: EvaluationCandidateReport) -> ReasoningConfig:
    """The effort the candidate's model ran at; a candidate recorded without a model has no catalog to resolve it."""
    return (
        candidate.reasoning if candidate.model_id is None else reasoning_in_use(candidate.reasoning, candidate.model_id)
    )


def evaluation_run_report_response(
    run: Any, report: EvaluationRunReport, run_budget: EvaluationRunBudgetResponse | None
) -> EvaluationRunReportResponse:
    executions: dict[int, list[Any]] = {candidate.candidate_position: [] for candidate in report.candidates}
    labels: dict[int, str | None] = {}
    for attempt in latest_candidate_attempts(run.questions):
        executions[attempt.candidate_position].append(attempt)
        labels[attempt.candidate_position] = attempt.label
    comparisons = compare_verdicts(run, executions)
    matched = matched_results(run, executions)
    judgings = {
        position: [
            (attempt.question_id, max(attempt.judge_attempts, key=lambda judge: judge.attempt_number))
            for attempt in attempts
            if attempt.judge_attempts
        ]
        for position, attempts in executions.items()
    }
    trials = {question.id: question_trial(question, run.trials_per_question) for question in run.questions}
    return EvaluationRunReportResponse(
        run_id=report.run_id,
        status=report.status,
        question_count=len(run.questions) // run.trials_per_question,
        trials_per_question=run.trials_per_question,
        planned_attempts=report.planned_attempts,
        eligible_attempts=report.eligible_attempts,
        total_cost=evaluation_report_metric_response(report.total_cost),
        max_cost_usd=report.max_cost_usd,
        judge=evaluation_judge_response(report.judge),
        scoring_judges=[evaluation_judge_response(judge) for judge in report.scoring_judges],
        run_budget=run_budget,
        total_execution_time=evaluation_report_metric_response(report.total_execution_time),
        questions=[
            EvaluationQuestionReportResponse(
                question_id=question.question_id,
                **trials[question.question_id].model_dump(),
                total_cost=evaluation_report_metric_response(question.total_cost),
                total_execution_time=evaluation_report_metric_response(question.total_execution_time),
            )
            for question in report.questions
        ],
        candidates=[
            EvaluationCandidateReportResponse(
                candidate_position=candidate.candidate_position,
                matched=matched[candidate.candidate_position],
                verdict_comparison=comparisons.get(candidate.candidate_position),
                label=labels[candidate.candidate_position],
                agent_id=candidate.agent_id,
                model_id=candidate.model_id,
                reasoning=candidate.reasoning,
                reasoning_in_use=_reasoning_in_use(candidate),
                planned_attempts=candidate.planned_attempts,
                eligible_attempts=candidate.eligible_attempts,
                scored_attempts=candidate.scored_attempts,
                passed_attempts=candidate.passed_attempts,
                failed_attempts=candidate.failed_attempts,
                execution_errors=_errors_by_category(executions[candidate.candidate_position]),
                judge_errors=_errors_by_category([judge for _, judge in judgings[candidate.candidate_position]]),
                failures=[
                    EvaluationAttemptFailureResponse(
                        question_id=question_id,
                        scenario_id=trials[question_id].scenario_id,
                        reason=judge.verdict["reason"],
                    )
                    for question_id, judge in judgings[candidate.candidate_position]
                    if judge.verdict is not None and judge.verdict["verdict"] == "fail"
                ],
                planned_task_success=evaluation_report_metric_response(candidate.planned_task_success),
                conditional_accuracy=evaluation_report_metric_response(candidate.conditional_accuracy),
                scoring_coverage=evaluation_report_metric_response(candidate.scoring_coverage),
                cost=evaluation_report_metric_response(candidate.cost),
                latency=evaluation_report_metric_response(candidate.latency),
                tokens=evaluation_report_metric_response(candidate.tokens),
            )
            for candidate in report.candidates
        ],
    )
