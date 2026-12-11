"""HTTP response models for evaluation run reports and report metrics."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.endpoints.eval_request_models import (
    EvaluationBudgetLimitResponse,
    EvaluationJudgeResponse,
    EvaluationRunBudgetResponse,
)
from framework.budget.funder_admission import AdmissionLimit
from framework.evals.run_status import EvaluationRunStatus
from framework.llm.reasoning import ReasoningConfig
from framework.services.evaluation_run_service import (
    EvaluationModelConfig,
    EvaluationReportMetric,
    EvaluationReportMetricStatus,
    EvaluationReportMetricUnit,
    EvaluationRunReport,
)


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


class EvaluationCandidateReportResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_position: int
    agent_id: str
    model_id: str | None
    reasoning: ReasoningConfig
    planned_attempts: int
    eligible_attempts: int
    scored_attempts: int
    passed_attempts: int
    failed_attempts: int
    planned_task_success: EvaluationReportMetricResponse
    conditional_accuracy: EvaluationReportMetricResponse
    scoring_coverage: EvaluationReportMetricResponse
    cost: EvaluationReportMetricResponse
    latency: EvaluationReportMetricResponse
    tokens: EvaluationReportMetricResponse


class EvaluationQuestionReportResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question_id: str
    position: int
    total_cost: EvaluationReportMetricResponse
    total_execution_time: EvaluationReportMetricResponse


class EvaluationRunReportResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    status: EvaluationRunStatus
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


def evaluation_run_report_response(
    report: EvaluationRunReport, run_budget: EvaluationRunBudgetResponse | None
) -> EvaluationRunReportResponse:
    return EvaluationRunReportResponse(
        run_id=report.run_id,
        status=report.status,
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
                position=question.position,
                total_cost=evaluation_report_metric_response(question.total_cost),
                total_execution_time=evaluation_report_metric_response(question.total_execution_time),
            )
            for question in report.questions
        ],
        candidates=[
            EvaluationCandidateReportResponse(
                candidate_position=candidate.candidate_position,
                agent_id=candidate.agent_id,
                model_id=candidate.model_id,
                reasoning=candidate.reasoning,
                planned_attempts=candidate.planned_attempts,
                eligible_attempts=candidate.eligible_attempts,
                scored_attempts=candidate.scored_attempts,
                passed_attempts=candidate.passed_attempts,
                failed_attempts=candidate.failed_attempts,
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
