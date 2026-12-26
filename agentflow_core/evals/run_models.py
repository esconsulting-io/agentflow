"""Shared evaluation request, run summary and attempt report types."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from agentflow_core.evals.run_status import EvaluationRunStatus
from agentflow_core.llm.reasoning import ReasoningConfig


@dataclass(frozen=True)
class EvaluationBulkActivity:
    """Progress of the bulk job a run is processing: its work items and how many have finished."""

    kind: EvaluationBulkKind
    enqueued: int
    done: int


@dataclass(frozen=True)
class EvaluationModelConfig:
    """One selected model and its exact reasoning configuration: a candidate, or a run's judge."""

    model_id: str
    reasoning: ReasoningConfig
    request_overrides: dict[str, Any] | None = None
    label: str | None = None


EvaluationBulkKind = Literal["rerun_failed", "rejudge"]
EvaluationVerdict = Literal["pass", "fail"]
EvaluationReportMetricStatus = Literal["available", "partial", "incomplete", "unavailable"]
EvaluationReportMetricProvenance = Literal["judge_verdicts", "execution_metrics", "usage_ledger"]
EvaluationReportMetricUnit = Literal[
    "ratio",
    "usd_total",
    "usd_per_candidate_execution",
    "seconds_total",
    "seconds_per_completed_attempt",
    "tokens_per_candidate_execution",
]


@dataclass(frozen=True)
class EvaluationReportMetric:
    """One report value with its denominator, attempt coverage, and measurement source."""

    value: float | None
    unit: EvaluationReportMetricUnit
    status: EvaluationReportMetricStatus
    provenance: EvaluationReportMetricProvenance
    covered_attempts: int
    total_attempts: int
    numerator: float | None = None
    denominator: int | None = None
    reason: str | None = None


@dataclass(frozen=True)
class EvaluationCandidateReport:
    """Report values for one candidate position in a run."""

    candidate_position: int
    agent_id: str
    model_id: str | None
    reasoning: ReasoningConfig
    planned_attempts: int
    eligible_attempts: int
    scored_attempts: int
    passed_attempts: int
    failed_attempts: int
    planned_task_success: EvaluationReportMetric
    conditional_accuracy: EvaluationReportMetric
    scoring_coverage: EvaluationReportMetric
    cost: EvaluationReportMetric
    latency: EvaluationReportMetric
    tokens: EvaluationReportMetric


@dataclass(frozen=True)
class EvaluationQuestionReport:
    """Recorded spend and execution time across every attempt for one question."""

    question_id: str
    position: int
    total_cost: EvaluationReportMetric
    total_execution_time: EvaluationReportMetric


@dataclass(frozen=True)
class EvaluationRunReport:
    """Authoritative report payload derived from one persisted run."""

    run_id: str
    status: EvaluationRunStatus
    max_cost_usd: Decimal | None
    judge: EvaluationModelConfig
    scoring_judges: Sequence[EvaluationModelConfig]
    planned_attempts: int
    eligible_attempts: int
    total_cost: EvaluationReportMetric
    total_execution_time: EvaluationReportMetric
    questions: Sequence[EvaluationQuestionReport]
    candidates: Sequence[EvaluationCandidateReport]


@dataclass(frozen=True)
class EvaluationRunListItem:
    """Bounded summary for one row in the Runs table."""

    id: str
    owner_user_id: str
    status: EvaluationRunStatus
    created_at: datetime
    updated_at: datetime
    question_set_ids: list[str]
    max_cost_usd: Decimal | None
    judge: EvaluationModelConfig
    first_question: str | None
    question_count: int
    candidate_attempt_count: int
    completed_candidate_attempt_count: int
    total_cost: EvaluationReportMetric
    total_execution_time: EvaluationReportMetric
    name: str | None = None
    agent_ids: list[str] = field(default_factory=list)
    model_ids: list[str] = field(default_factory=list)
    source_evaluation: dict[str, Any] | None = None


@dataclass(frozen=True)
class EvaluationAttemptTokens:
    """Tokens recorded in the usage ledger for one attempt; counts are null until every call is settled."""

    status: Literal["available", "incomplete"]
    reason: str | None
    input: int | None
    output: int | None
    cached: int | None
    reasoning: int | None
    total: int | None


@dataclass(frozen=True)
class EvaluationAttemptMetrics:
    """What one candidate or judge attempt cost, how long it took, and what it did, from its own conversation."""

    cost: EvaluationReportMetric
    held_usd: Decimal | None
    execution_time: EvaluationReportMetric
    approval_wait: EvaluationReportMetric
    tokens: EvaluationAttemptTokens
    llm_calls: int
    tool_calls: int
    started_at: datetime | None
    completed_at: datetime | None
    waiting_for_user: bool = False
    skill_loads: int = 0
