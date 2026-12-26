"""Serialize evaluation runs, candidates and attempts."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field

from agentflow_core.agents.conversation_system_prompts import get_system_prompt_uses
from agentflow_core.app.endpoints.eval_question_sets import EvaluationSavedQuestionTurn
from agentflow_core.app.endpoints.eval_report_responses import (
    EvaluationQuestionTrialResponse,
    EvaluationReportMetricResponse,
    evaluation_judge_response,
    evaluation_report_metric_response,
    question_trial,
)
from agentflow_core.app.endpoints.eval_request_models import (
    EvaluationBulkActivityResponse,
    EvaluationJudgeResponse,
    EvaluationMonthlyBudgetResponse,
    EvaluationRunBudgetResponse,
)
from agentflow_core.evals.evaluation_lab import EvaluationLabRunLink
from agentflow_core.evals.judge_contract import (
    EvaluationJudgeContract,
    EvaluationJudgeTurnVerdict,
    EvaluationScoredVerdict,
)
from agentflow_core.evals.judge_reviews import reserved_sets
from agentflow_core.evals.regression import ProductRunReceipt, request_overrides_digest
from agentflow_core.evals.repetitions import RepetitionSummary, repetition_summary
from agentflow_core.evals.run_models import EvaluationAttemptMetrics, EvaluationBulkKind, EvaluationRunListItem
from agentflow_core.evals.tool_behavior import EvaluationToolMock
from agentflow_core.evals.trials import EvaluationTrialSummary, paired_trials, trial_summary
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.evaluation_runs.reports import run_judge
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.models.candidate_config_overrides import RunOverrides, candidate_overrides_from_request
from agentflow_core.models.evaluation_configuration import EvaluationAgentConfiguration, EvaluationConfigurationSummary
from agentflow_core.models.system_prompt_provenance import SystemPromptUse

EvaluationRunStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
EvaluationCandidateAttemptStatus = Literal["pending", "running", "completed", "failed", "unknown", "not_run"]
EvaluationJudgeAttemptStatus = Literal["pending", "running", "completed", "failed", "unknown", "not_run"]


class EvaluationJudgeAttemptResponse(BaseModel):
    system_prompt_provenance: list[SystemPromptUse] = Field(default_factory=list)
    judge_contract: EvaluationJudgeContract | None = None
    id: str
    candidate_attempt_id: str
    judge_agent_id: str
    model_id: str = Field(description="The judge model this attempt dispatched with: the run's, or a re-judge's.")
    reasoning: ReasoningConfig = Field(description="The judge reasoning this attempt dispatched with.")
    attempt_number: int
    conversation_id: str | None
    status: EvaluationJudgeAttemptStatus
    verdict: EvaluationScoredVerdict | None
    turn_verdicts: list[EvaluationJudgeTurnVerdict] | None = Field(
        description="Model scores include every turn. Tool-requirement scores include only failing turns; "
        "others are unscored."
    )
    error: str | None
    error_category: str | None
    metrics: EvaluationAttemptMetricsResponse

    @computed_field
    @property
    def human_review_available(self) -> bool:
        return (
            self.status == "completed"
            and self.verdict is not None
            and self.verdict.method != "verdict_match"
            and self.judge_contract is not None
        )


class EvaluationCandidateAttemptResponse(BaseModel):
    system_prompt_provenance: list[SystemPromptUse] = Field(default_factory=list)
    label: str | None = None
    overrides: RunOverrides | None = Field(
        default=None, description="The per-call settings and resource/prompt selections this attempt ran with."
    )
    request_overrides_sha256: str | None = Field(
        default=None,
        pattern=r"^[a-f0-9]{64}$",
        description="Digest of the persisted per-call settings, including explicit null; absent on older exports.",
    )
    id: str
    question_id: str
    agent_id: str
    model_id: str | None
    reasoning: ReasoningConfig
    candidate_position: int
    attempt_number: int
    conversation_id: str | None
    candidate_answer: str | None = Field(description="The candidate's final answer to the question's last turn.")
    status: EvaluationCandidateAttemptStatus
    error: str | None
    error_category: str | None
    failed_turn: int | None = Field(
        description="The 1-based turn whose chat failed, timed out or was cancelled; null unless the worker failed it."
    )
    metrics: EvaluationAttemptMetricsResponse
    judge_attempts: list[EvaluationJudgeAttemptResponse]


class EvaluationQuestionResponse(EvaluationQuestionTrialResponse):
    id: str
    turns: list[EvaluationSavedQuestionTurn]
    eval_environment: str | None
    tool_mocks: list[EvaluationToolMock] = Field(default_factory=list)
    tool_effects_mode: Literal["live", "isolated"] | None = Field(default=None, exclude_if=lambda value: value is None)
    candidate_attempts: list[EvaluationCandidateAttemptResponse]


class EvaluationRunCandidateResponse(BaseModel):
    """One candidate position's configuration, so readers can tell variants of one agent and model apart."""

    model_config = ConfigDict(extra="forbid")

    candidate_position: int
    label: str | None
    agent_id: str
    model_id: str | None
    reasoning: ReasoningConfig
    overrides: RunOverrides | None = Field(
        description="The per-call settings and resource/prompt selections the candidate ran with; null for none."
    )


class EvaluationRunResponse(BaseModel):
    name: str | None = None
    is_holdout: bool = False
    is_skill_preview: bool = False
    source_evaluation: EvaluationLabRunLink | None = None
    trial_summary: EvaluationTrialSummary | None = None
    trials_per_question: int = 1
    repetition_summary: RepetitionSummary | None = None
    agent_configuration: EvaluationConfigurationSummary | None = None
    id: str
    owner_user_id: str = Field(description="Canonical principal ID of the tenant member who launched the run.")
    status: EvaluationRunStatus
    created_at: datetime
    updated_at: datetime
    question_set_ids: list[str]
    max_cost_usd: Decimal | None
    judge: EvaluationJudgeResponse
    activity: EvaluationBulkActivityResponse | None = Field(
        description="The bulk rerun or re-judge the run is processing; null when it is processing none."
    )
    candidates: list[EvaluationRunCandidateResponse] = Field(
        description="Each candidate position's configuration, ordered by position."
    )
    questions: list[EvaluationQuestionResponse]


class EvaluationBulkActionPreflightResponse(EvaluationMonthlyBudgetResponse):
    """How many attempts a bulk request would queue now, the judge they use, and the headroom they are admitted in.

    The bulk request is refused when a limit cannot be read, has nothing left, or has less left than
    ``projected_cost_usd``. Every provider call it queues is still admitted against these limits when dispatched.
    """

    model_config = ConfigDict(extra="forbid")

    kind: EvaluationBulkKind
    count: int
    judge: EvaluationJudgeResponse
    projected_cost_usd: Decimal | None = Field(
        description=(
            "count times this run's mean exact cost per item so far (a candidate attempt with its judge for "
            "rerun_failed, a judge attempt for rejudge). A projection, never spend; null until such an item of the "
            "run has an exact cost."
        )
    )
    max_cost_usd: Decimal | None
    run_budget: EvaluationRunBudgetResponse | None


class EvaluationAttemptTokensResponse(BaseModel):
    """Tokens from the attempt's usage-ledger rows; every count is null while any of its provider calls is unsettled.

    ``cached`` and ``reasoning`` are parts of ``input`` and ``output``; ``total`` is ``input + output``.
    """

    model_config = ConfigDict(extra="forbid")

    status: Literal["available", "incomplete"]
    reason: str | None
    input: int | None
    output: int | None
    cached: int | None
    reasoning: int | None
    total: int | None


class EvaluationAttemptMetricsResponse(BaseModel):
    """Measures of one candidate or judge attempt, each read from that attempt's own conversation."""

    model_config = ConfigDict(extra="forbid")

    cost: EvaluationReportMetricResponse = Field(
        description=(
            "Exact settled USD from the usage ledger. Incomplete, with a null value, while the attempt is unfinished "
            "or any provider call it made has no settled charge; available at 0 only when nothing was charged."
        )
    )
    held_usd: Decimal | None = Field(
        description=(
            "Admission holds still retained on this attempt's unsettled provider calls: money may have moved, up to "
            "this amount. It is never a cost. Null when nothing is held."
        )
    )
    execution_time: EvaluationReportMetricResponse = Field(
        description="Root agent execution time excluding approval waits, in seconds."
    )
    approval_wait: EvaluationReportMetricResponse
    waiting_for_user: bool = Field(description="A conversation run is waiting for user input or approval.")
    tokens: EvaluationAttemptTokensResponse
    llm_calls: int = Field(description="Provider calls armed for the attempt, whatever their outcome.")
    skill_loads: int
    tool_calls: int = Field(description="Tool requests recorded in the attempt's conversation.")
    started_at: datetime | None = Field(description="When the attempt's conversation run started.")
    completed_at: datetime | None = Field(description="When its conversation run finished; null until then.")


class EvaluationRunListItemResponse(BaseModel):
    name: str | None = None
    agent_ids: list[str] = Field(default_factory=list)
    model_ids: list[str] = Field(default_factory=list)
    id: str
    owner_user_id: str = Field(description="Canonical principal ID of the tenant member who launched the run.")
    status: EvaluationRunStatus
    created_at: datetime
    updated_at: datetime
    question_set_ids: list[str]
    max_cost_usd: Decimal | None
    judge: EvaluationJudgeResponse
    source_evaluation: EvaluationLabRunLink | None = None
    first_question: str | None
    question_count: int
    candidate_attempt_count: int
    completed_candidate_attempt_count: int = Field(
        ge=0,
        description="Agent attempts whose execution completed; excludes queued, running and unsuccessful attempts.",
    )
    total_cost: EvaluationReportMetricResponse
    total_execution_time: EvaluationReportMetricResponse


class EvaluationRunListResponse(BaseModel):
    runs: list[EvaluationRunListItemResponse]
    total: int
    limit: int
    offset: int
    has_more: bool
    next_cursor: str | None = Field(default=None, description="Continue the listing; null on the last page.")


class EvaluationRunPageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[EvaluationRunListItemResponse]
    next_cursor: str | None


def _evaluation_attempt_metrics_response(metrics: EvaluationAttemptMetrics) -> EvaluationAttemptMetricsResponse:
    tokens = metrics.tokens
    return EvaluationAttemptMetricsResponse(
        cost=evaluation_report_metric_response(metrics.cost),
        held_usd=metrics.held_usd,
        execution_time=evaluation_report_metric_response(metrics.execution_time),
        approval_wait=evaluation_report_metric_response(metrics.approval_wait),
        waiting_for_user=metrics.waiting_for_user,
        tokens=EvaluationAttemptTokensResponse(
            status=tokens.status,
            reason=tokens.reason,
            input=tokens.input,
            output=tokens.output,
            cached=tokens.cached,
            reasoning=tokens.reasoning,
            total=tokens.total,
        ),
        llm_calls=metrics.llm_calls,
        tool_calls=metrics.tool_calls,
        skill_loads=metrics.skill_loads,
        started_at=metrics.started_at,
        completed_at=metrics.completed_at,
    )


def _trial_summary(run: Any) -> EvaluationTrialSummary | None:
    if run.trials_per_question <= 1 or not run.questions:
        return None
    if getattr(run, "source_evaluation", None):
        return trial_summary(
            ProductRunReceipt.model_validate(run, from_attributes=True),
            EvaluationLabRunLink.model_validate(run.source_evaluation),
        )
    positions = {a.candidate_position for a in run.questions[0].candidate_attempts}
    if len(positions) < 2 or not getattr(run, "agent_configuration", None):
        return None
    return paired_trials(
        ProductRunReceipt.model_validate(run, from_attributes=True),
        trials=run.trials_per_question,
        baseline_position=0,
        candidate_count=len(positions),
        comparisons=len(positions) - 1,
    )


def run_candidate_responses(run: Any) -> list[EvaluationRunCandidateResponse]:
    return [
        EvaluationRunCandidateResponse(
            candidate_position=attempt.candidate_position,
            label=getattr(attempt, "label", None),
            agent_id=attempt.agent_id,
            model_id=attempt.model_id,
            reasoning=ReasoningConfig.model_validate(attempt.reasoning),
            overrides=candidate_overrides_from_request(attempt.request_overrides),
        )
        for attempt in sorted(
            {
                attempt.candidate_position: attempt
                for question in run.questions
                for attempt in question.candidate_attempts
            }.values(),
            key=lambda attempt: attempt.candidate_position,
        )
    ]


async def evaluation_run_response(run: Any) -> EvaluationRunResponse:
    metrics = await EvaluationRunService.get_attempt_metrics(run.id)
    activity = await EvaluationRunService.get_bulk_activity(run)
    prompt_uses = await get_system_prompt_uses(
        [
            item.conversation_id
            for question in run.questions
            for attempt in question.candidate_attempts
            for item in (attempt, *attempt.judge_attempts)
            if item.conversation_id is not None
        ]
    )
    return EvaluationRunResponse(
        id=run.id,
        name=run.name,
        is_holdout=bool(run.questions)
        and (
            any(q.turns[0].get("review_split") == "holdout" for q in run.questions)
            or not set(run.question_set_ids).isdisjoint(await reserved_sets())
        ),
        is_skill_preview=(
            getattr(run, "agent_configuration", None) is not None
            and run.agent_configuration.get("skill_preview") is not None
        ),
        owner_user_id=run.owner_user_id,
        trials_per_question=run.trials_per_question,
        repetition_summary=repetition_summary(run, metrics) if run.trials_per_question > 1 else None,
        source_evaluation=getattr(run, "source_evaluation", None),
        trial_summary=_trial_summary(run),
        agent_configuration=(
            EvaluationAgentConfiguration.model_validate(run.agent_configuration).summary()
            if getattr(run, "agent_configuration", None) is not None
            else None
        ),
        status=run.status,
        created_at=run.created_at,
        updated_at=run.updated_at,
        question_set_ids=run.question_set_ids,
        max_cost_usd=run.max_cost_usd,
        judge=evaluation_judge_response(run_judge(run)),
        activity=(
            EvaluationBulkActivityResponse(kind=activity.kind, enqueued=activity.enqueued, done=activity.done)
            if activity is not None
            else None
        ),
        candidates=run_candidate_responses(run),
        questions=[
            EvaluationQuestionResponse(
                id=question.id,
                **question_trial(question, run.trials_per_question).model_dump(),
                tool_mocks=question.tool_mocks,
                tool_effects_mode=question.tool_effects_mode,
                turns=question.turns,
                eval_environment=question.eval_environment,
                candidate_attempts=[
                    EvaluationCandidateAttemptResponse(
                        system_prompt_provenance=[
                            use
                            for use in prompt_uses.get(attempt.conversation_id, [])
                            if use.agent_id == attempt.agent_id
                        ],
                        id=attempt.id,
                        label=getattr(attempt, "label", None),
                        overrides=candidate_overrides_from_request(attempt.request_overrides),
                        request_overrides_sha256=request_overrides_digest(attempt.request_overrides),
                        question_id=attempt.question_id,
                        agent_id=attempt.agent_id,
                        model_id=attempt.model_id,
                        reasoning=ReasoningConfig.model_validate(attempt.reasoning),
                        candidate_position=attempt.candidate_position,
                        attempt_number=attempt.attempt_number,
                        conversation_id=attempt.conversation_id,
                        candidate_answer=attempt.candidate_answer,
                        status=attempt.status,
                        error=attempt.error,
                        error_category=attempt.error_category,
                        failed_turn=attempt.failed_turn,
                        metrics=_evaluation_attempt_metrics_response(metrics[attempt.id]),
                        judge_attempts=[
                            EvaluationJudgeAttemptResponse(
                                system_prompt_provenance=[
                                    use
                                    for use in prompt_uses.get(judge_attempt.conversation_id, [])
                                    if use.agent_id == judge_attempt.judge_agent_id
                                ],
                                id=judge_attempt.id,
                                candidate_attempt_id=judge_attempt.candidate_attempt_id,
                                judge_agent_id=judge_attempt.judge_agent_id,
                                model_id=judge_attempt.model_id,
                                reasoning=ReasoningConfig.model_validate(judge_attempt.reasoning),
                                attempt_number=judge_attempt.attempt_number,
                                conversation_id=judge_attempt.conversation_id,
                                status=judge_attempt.status,
                                verdict=(
                                    EvaluationScoredVerdict.model_validate(judge_attempt.verdict)
                                    if judge_attempt.verdict is not None
                                    else None
                                ),
                                turn_verdicts=judge_attempt.turn_verdicts,
                                judge_contract=judge_attempt.judge_contract,
                                error=judge_attempt.error,
                                error_category=judge_attempt.error_category,
                                metrics=_evaluation_attempt_metrics_response(metrics[judge_attempt.id]),
                            )
                            for judge_attempt in attempt.judge_attempts
                        ],
                    )
                    for attempt in question.candidate_attempts
                ],
            )
            for question in run.questions
        ],
    )


def _evaluation_run_list_item_response(
    run: EvaluationRunListItem,
) -> EvaluationRunListItemResponse:
    return EvaluationRunListItemResponse(
        id=run.id,
        name=run.name,
        owner_user_id=run.owner_user_id,
        status=run.status,
        created_at=run.created_at,
        updated_at=run.updated_at,
        question_set_ids=run.question_set_ids,
        max_cost_usd=run.max_cost_usd,
        judge=evaluation_judge_response(run.judge),
        first_question=run.first_question,
        source_evaluation=(
            EvaluationLabRunLink.model_validate(run.source_evaluation) if run.source_evaluation is not None else None
        ),
        agent_ids=run.agent_ids,
        model_ids=run.model_ids,
        question_count=run.question_count,
        candidate_attempt_count=run.candidate_attempt_count,
        completed_candidate_attempt_count=run.completed_candidate_attempt_count,
        total_cost=evaluation_report_metric_response(run.total_cost),
        total_execution_time=evaluation_report_metric_response(run.total_execution_time),
    )
