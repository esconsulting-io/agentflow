"""Persistence for evaluation runs, candidate attempts, and judge attempts."""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
import hashlib
import json
from typing import Any, Literal, NamedTuple, cast
import uuid

from sqlalchemy import (
    DateTime,
    Select,
    and_,
    case,
    cast as sql_cast,
    func,
    literal,
    null,
    or_,
    select,
    text,
    tuple_,
    union,
    union_all,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from framework.batch.job_store import (
    BatchJobClaimLost,
    BatchJobOwnership,
    JobMetadata,
    create_job_in_session,
    fail_queued_job_if_generation_in_session,
    find_job_by_idempotency_key,
    mark_cancelled_in_session,
    mark_failed_in_session,
)
from framework.billing.conversation_spend import conversation_spend_select
from framework.budget.run_budget import RunBudget
from framework.database._sqlstate import constraint_name
from framework.database.connection import get_database
from framework.database.migration_models import (
    ConversationPart,
    ConversationRun,
    EvaluationCandidateAttempt,
    EvaluationJudgeAttempt,
    EvaluationQuestion,
    EvaluationQuestionSet,
    EvaluationQuestionSetItem,
    EvaluationRequestReceipt,
    EvaluationRun,
    ExecutionMetric,
)
from framework.evals.datasets import EvaluationQuestionInput, QuestionTurn
from framework.evals.judge_contract import EvaluationJudgeContract
from framework.evals.question_sets import find_packaged_question_set
from framework.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from framework.execution.scoped_runtime import capture_runtime_model_policy_overlay
from framework.extensions.eval_environments import eval_environment_registry
from framework.identity.principal import AuthenticatedPrincipal
from framework.llm.reasoning import ReasoningConfig
from framework.models.enums import ExecutionType
from framework.models.evaluation_configuration import EvaluationAgentConfiguration
from framework.models.evaluation_lab import EvaluationLabRunReference
from framework.services.evaluation_config_integrity import capture_configuration, require_configuration_fingerprint
from framework.services.evaluation_dataset_sources import (
    DatasetQuestionSource,
    DatasetSourceChanged,
    read_dataset_question_source,
)
from framework.utils.datetime_utils import utc_now_naive


@dataclass(frozen=True)
class EvaluationCandidateAttemptUpdate:
    """Terminal state captured for one candidate execution."""

    attempt_id: str
    status: Literal["completed", "failed", "unknown"]
    conversation_id: str | None = None
    candidate_answer: str | None = None
    error: str | None = None
    error_category: str | None = None
    failed_turn: int | None = None


@dataclass(frozen=True)
class EvaluationJudgeAttemptUpdate:
    """Terminal state captured for one judge execution."""

    judge_attempt_id: str
    status: Literal["completed", "failed", "unknown"]
    conversation_id: str | None = None
    verdict: dict[str, str] | None = None
    turn_verdicts: list[dict[str, Any]] | None = None
    error: str | None = None
    error_category: str | None = None


@dataclass(frozen=True)
class EvaluationBulkActivity:
    """Progress of the bulk job a run is processing: its work items and how many have finished."""

    kind: EvaluationBulkKind
    enqueued: int
    done: int


@dataclass(frozen=True)
class EvaluationQuestionSetInput:
    """Question-set content supplied by the API boundary."""

    name: str
    questions: Sequence[EvaluationQuestionInput]
    eval_environment: str | None = None


@dataclass(frozen=True)
class EvaluationModelConfig:
    """One selected model and its exact reasoning configuration: a candidate, or a run's judge."""

    model_id: str
    reasoning: ReasoningConfig
    request_overrides: dict[str, Any] | None = None
    label: str | None = None


def _turn_rows(turns: Sequence[QuestionTurn]) -> list[dict[str, Any]]:
    """The JSON stored for a question's turns."""
    return [turn.model_dump(exclude_defaults=True) for turn in turns]


EvaluationRunStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
EvaluationBulkKind = Literal["rerun_failed", "rejudge"]
EvaluationVerdict = Literal["pass", "fail"]
_BULK_TARGETS: dict[EvaluationBulkKind, str] = {
    "rerun_failed": "failed candidate attempts to rerun",
    "rejudge": "completed candidate attempts to re-judge",
}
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


class _AttemptMeasures(NamedTuple):
    """Ledger and execution measures of one candidate or judge attempt; see ``_attempt_measures_select``.

    A ``*_gap`` names why the attempt's measure is not known (``None`` when it is); report metrics
    aggregate only the attempts without a gap and count the others.
    """

    conversation_id: str | None
    spend_gap: str | None
    settled_usd: Decimal
    metrics_gap: str | None
    duration_gap: str | None
    total_tokens: int
    root_duration_ms: int
    successful_root_duration_rows: int
    execution_duration_ms: int


def _attempt_measures_select(run_ids: Sequence[str]) -> Select[Any]:
    """The one measurement rule for every candidate and judge attempt of the given runs.

    Candidate, question, run, and run-list metrics all aggregate these rows, so they cannot
    disagree about the same attempt. Spend is known only when the attempt is terminal and
    every provider attempt armed for its conversation is settled in the ledger or provably
    rejected. An answered attempt with no ledger evidence at all is not known zero: something
    was dispatched that the ledger cannot see. Execution measures are known only when the
    attempt is terminal with a certain outcome and its conversation reported agent metrics.
    """
    attempts = union_all(
        select(
            EvaluationQuestion.run_id,
            EvaluationCandidateAttempt.id.label("attempt_id"),
            EvaluationCandidateAttempt.status,
            EvaluationCandidateAttempt.conversation_id,
        )
        .join(EvaluationQuestion, EvaluationQuestion.id == EvaluationCandidateAttempt.question_id)
        .where(EvaluationQuestion.run_id.in_(run_ids)),
        select(
            EvaluationQuestion.run_id,
            EvaluationJudgeAttempt.id.label("attempt_id"),
            EvaluationJudgeAttempt.status,
            EvaluationJudgeAttempt.conversation_id,
        )
        .join(EvaluationCandidateAttempt, EvaluationCandidateAttempt.id == EvaluationJudgeAttempt.candidate_attempt_id)
        .join(EvaluationQuestion, EvaluationQuestion.id == EvaluationCandidateAttempt.question_id)
        .where(EvaluationQuestion.run_id.in_(run_ids)),
    ).cte("evaluation_attempts")
    # Inlined, so the planner estimates every lookup below from the attempt tables' statistics, not a CTE's defaults.
    attempts = attempts.prefix_with("NOT MATERIALIZED")
    conversation_ids = select(attempts.c.conversation_id).where(attempts.c.conversation_id.is_not(None))
    ledger = conversation_spend_select(conversation_ids).cte("evaluation_attempt_ledger")
    executions = _execution_metrics_select(conversation_ids).cte("evaluation_attempt_executions")
    unfinished = (
        (attempts.c.status.in_(("pending", "running")), literal("not finished")),
        (attempts.c.status == "unknown", literal("unknown outcome")),
    )
    completed = attempts.c.status == "completed"
    spend_gap = case(
        (attempts.c.status.in_(("pending", "running")), "not finished"),
        (
            and_(
                attempts.c.status.in_(("completed", "unknown")),
                or_(attempts.c.conversation_id.is_(None), ledger.c.attempts.is_(None)),
            ),
            "no ledger record",
        ),
        (ledger.c.unresolved_attempts > 0, "unsettled hold"),
        else_=null(),
    )
    metrics_gap = case(
        *unfinished,
        (
            or_(
                and_(completed, attempts.c.conversation_id.is_(None)),
                and_(attempts.c.conversation_id.is_not(None), executions.c.conversation_id.is_(None)),
            ),
            "missing execution metrics",
        ),
        else_=null(),
    )
    duration_gap = func.coalesce(
        metrics_gap,
        case(
            (
                and_(attempts.c.conversation_id.is_not(None), executions.c.execution_duration_rows == 0),
                "missing execution time",
            ),
            else_=null(),
        ),
    )
    return (
        select(
            attempts.c.run_id,
            attempts.c.attempt_id,
            attempts.c.status,
            attempts.c.conversation_id,
            spend_gap.label("spend_gap"),
            func.coalesce(ledger.c.settled_usd, 0).label("settled_usd"),
            func.coalesce(ledger.c.held_usd, 0).label("held_usd"),
            func.coalesce(ledger.c.attempts, 0).label("llm_calls"),
            *(
                func.coalesce(ledger.c[column], 0).label(column)
                for column in ("input_tokens", "output_tokens", "cached_tokens", "reasoning_tokens")
            ),
            metrics_gap.label("metrics_gap"),
            duration_gap.label("duration_gap"),
            *(
                func.coalesce(executions.c[column], 0).label(column)
                for column in (
                    "total_tokens",
                    "root_duration_ms",
                    "successful_root_duration_rows",
                    "execution_duration_ms",
                    "execution_duration_rows",
                    "approval_wait_ms",
                )
            ),
        )
        .outerjoin(ledger, ledger.c.conversation_id == attempts.c.conversation_id)
        .outerjoin(executions, executions.c.conversation_id == attempts.c.conversation_id)
    )


class _Contribution(NamedTuple):
    """What a group of attempts adds to one report metric: ``gap`` is ``None`` when its measure is known."""

    gap: str | None
    amount: Decimal
    executions: int
    attempts: int = 1


_MEAN_UNITS = frozenset(
    {"usd_per_candidate_execution", "seconds_per_completed_attempt", "tokens_per_candidate_execution"}
)


def _coverage_metric(
    contributions: Iterable[_Contribution],
    *,
    unit: EvaluationReportMetricUnit,
    provenance: EvaluationReportMetricProvenance,
    empty_reason: str | None = None,
) -> EvaluationReportMetric:
    """Aggregate the attempts whose measure is known, and count the ones whose measure is not.

    The value is the exact mean or total over known attempts only; an unknown attempt's hold or
    estimate never enters it. ``partial`` when some attempts are unknown and known executions yield a
    value, ``incomplete`` (null value) when none do, ``unavailable`` when no mean could be measured.
    """
    gaps: Counter[str] = Counter()
    numerator = Decimal(0)
    denominator = 0
    total_attempts = 0
    for contribution in contributions:
        total_attempts += contribution.attempts
        if contribution.gap is None:
            numerator += contribution.amount
            denominator += contribution.executions
        else:
            gaps[contribution.gap] += contribution.attempts
    uncovered = gaps.total()
    covered = total_attempts - uncovered
    # A total over known attempts that executed nothing says nothing while others are unknown.
    if unit in _MEAN_UNITS:
        value = float(numerator / denominator) if denominator else None
    else:
        value = float(numerator) if denominator or not uncovered else None
    if uncovered:
        status: EvaluationReportMetricStatus = "incomplete" if value is None else "partial"
        measured = "settled" if provenance == "usage_ledger" else "measured"
        breakdown = ", ".join(f"{count} {gap}" for gap, count in sorted(gaps.items()))
        reason: str | None = f"{uncovered} of {total_attempts} attempts not {measured} ({breakdown})."
    elif value is None:
        status, reason = "unavailable", empty_reason
    else:
        status, reason = "available", None
    return EvaluationReportMetric(
        value=value,
        unit=unit,
        status=status,
        provenance=provenance,
        numerator=None if value is None else float(numerator),
        denominator=denominator,
        covered_attempts=covered,
        total_attempts=total_attempts,
        reason=reason,
    )


def _spend(measures: _AttemptMeasures) -> _Contribution:
    return _Contribution(measures.spend_gap, measures.settled_usd, int(measures.conversation_id is not None))


def _execution_time(measures: _AttemptMeasures) -> _Contribution:
    return _Contribution(
        measures.duration_gap, Decimal(measures.execution_duration_ms) / 1000, int(measures.conversation_id is not None)
    )


def _execution_metrics_select(conversation_ids: Select[Any]) -> Select[Any]:
    """Per-conversation agent execution aggregates; root rows are those joined to their conversation run."""
    successful_root_duration = and_(
        ConversationRun.id.is_not(None),
        ConversationRun.status == "completed",
        ExecutionMetric.success.is_(True),
        ExecutionMetric.duration_ms.is_not(None),
    )
    root_execution_duration = and_(
        ConversationRun.id.is_not(None),
        ExecutionMetric.duration_ms.is_not(None),
    )
    # Union overlapping gates before subtracting them: parallel approvals are one wall-clock wait.
    gates = (
        select(
            ConversationPart.conversation_id,
            ConversationPart.root_call_id,
            func.range_agg(
                func.tsrange(
                    sql_cast(ConversationPart.extra_metadata["approval_requested_at"].astext, DateTime),
                    ConversationPart.started_at,
                    "[)",
                )
            ).label("intervals"),
        )
        .where(
            ConversationPart.conversation_id.in_(conversation_ids),
            ConversationPart.extra_metadata.has_key("approval_wait_ms"),
        )
        .group_by(ConversationPart.conversation_id, ConversationPart.root_call_id)
        .cte("evaluation_approval_gates")
    )
    intervals = func.unnest(gates.c.intervals).table_valued("interval").render_derived().lateral()
    waits = (
        select(
            gates.c.conversation_id,
            gates.c.root_call_id,
            (
                func.sum(func.extract("epoch", func.upper(intervals.c.interval) - func.lower(intervals.c.interval)))
                * 1000
            ).label("wait_ms"),
        )
        .select_from(gates.join(intervals, literal(True)))
        .group_by(gates.c.conversation_id, gates.c.root_call_id)
        .cte("evaluation_approval_waits")
    )
    wait_ms = func.coalesce(waits.c.wait_ms, 0)
    active_ms = func.greatest(0, ExecutionMetric.duration_ms - wait_ms)
    return (
        select(
            ExecutionMetric.conversation_id,
            func.coalesce(func.sum(ExecutionMetric.total_tokens), 0).label("total_tokens"),
            func.coalesce(func.sum(case((successful_root_duration, active_ms), else_=0)), 0).label("root_duration_ms"),
            func.coalesce(func.sum(case((successful_root_duration, 1), else_=0)), 0).label(
                "successful_root_duration_rows"
            ),
            func.coalesce(func.sum(case((root_execution_duration, active_ms), else_=0)), 0).label(
                "execution_duration_ms"
            ),
            func.coalesce(func.sum(case((root_execution_duration, 1), else_=0)), 0).label("execution_duration_rows"),
            func.coalesce(func.sum(case((root_execution_duration, wait_ms), else_=0)), 0).label("approval_wait_ms"),
        )
        .outerjoin(
            ConversationRun,
            and_(
                ConversationRun.conversation_id == ExecutionMetric.conversation_id,
                ConversationRun.root_call_id == ExecutionMetric.call_id,
            ),
        )
        .outerjoin(
            waits,
            and_(
                waits.c.conversation_id == ExecutionMetric.conversation_id,
                waits.c.root_call_id == ExecutionMetric.call_id,
            ),
        )
        .where(
            ExecutionMetric.conversation_id.in_(conversation_ids),
            ExecutionMetric.execution_type == ExecutionType.AGENT.value,
        )
        .group_by(ExecutionMetric.conversation_id)
    )


def _attempt_metrics_select(run_id: str) -> Select[Any]:
    """Every candidate and judge attempt of one run with its ledger, execution, and transcript measures."""
    measures = _attempt_measures_select([run_id]).cte("evaluation_attempt_measures")
    conversation_ids = select(measures.c.conversation_id).where(measures.c.conversation_id.is_not(None))
    runs = (
        select(
            ConversationRun.conversation_id,
            func.min(ConversationRun.started_at).label("started_at"),
            func.bool_or(ConversationRun.status == "waiting_for_user").label("waiting_for_user"),
            case(
                (func.bool_or(ConversationRun.completed_at.is_(None)), None),
                else_=func.max(ConversationRun.completed_at),
            ).label("completed_at"),
        )
        .where(ConversationRun.conversation_id.in_(conversation_ids))
        .group_by(ConversationRun.conversation_id)
        .cte("evaluation_attempt_runs")
    )
    tool_calls = (
        select(ConversationPart.conversation_id, func.count().label("tool_calls"))
        .where(
            ConversationPart.conversation_id.in_(conversation_ids),
            ConversationPart.part_type == "tool_request",
            ConversationPart.replaced_at.is_(None),
        )
        .group_by(ConversationPart.conversation_id)
        .cte("evaluation_attempt_tool_calls")
    )
    return (
        select(
            measures,
            runs.c.started_at,
            runs.c.completed_at,
            func.coalesce(runs.c.waiting_for_user, False).label("waiting_for_user"),
            func.coalesce(tool_calls.c.tool_calls, 0).label("tool_calls"),
        )
        .outerjoin(runs, runs.c.conversation_id == measures.c.conversation_id)
        .outerjoin(tool_calls, tool_calls.c.conversation_id == measures.c.conversation_id)
    )


def _attempt_execution_time(row: Any, *, approval_wait: bool = False) -> EvaluationReportMetric:
    if row.status in {"pending", "running"}:
        reason: str | None = "The attempt has not finished."
    elif row.conversation_id is None:
        return EvaluationReportMetric(
            value=None,
            unit="seconds_total",
            status="unavailable",
            provenance="execution_metrics",
            denominator=0,
            covered_attempts=0,
            total_attempts=1,
            reason="The attempt never started a conversation.",
        )
    elif not row.execution_duration_rows:
        reason = "No execution time was recorded for this attempt's conversation."
    else:
        seconds = float(row.approval_wait_ms if approval_wait else row.execution_duration_ms) / 1000
        return EvaluationReportMetric(
            value=seconds,
            unit="seconds_total",
            status="available",
            provenance="execution_metrics",
            numerator=seconds,
            denominator=1,
            covered_attempts=1,
            total_attempts=1,
        )
    return EvaluationReportMetric(
        value=None,
        unit="seconds_total",
        status="incomplete",
        provenance="execution_metrics",
        denominator=1,
        covered_attempts=0,
        total_attempts=1,
        reason=reason,
    )


def _attempt_measures(row: Any) -> _AttemptMeasures:
    return _AttemptMeasures(*(getattr(row, field) for field in _AttemptMeasures._fields))


def _attempt_metrics(row: Any) -> EvaluationAttemptMetrics:
    cost = _coverage_metric([_spend(_attempt_measures(row))], unit="usd_total", provenance="usage_ledger")
    known = cost.status == "available"
    held_usd = Decimal(row.held_usd)
    counts = (row.input_tokens, row.output_tokens, row.cached_tokens, row.reasoning_tokens)
    return EvaluationAttemptMetrics(
        cost=cost,
        held_usd=held_usd if held_usd else None,
        execution_time=_attempt_execution_time(row),
        approval_wait=_attempt_execution_time(row, approval_wait=True),
        waiting_for_user=row.waiting_for_user,
        tokens=EvaluationAttemptTokens(
            status="available" if known else "incomplete",
            reason=cost.reason,
            input=counts[0] if known else None,
            output=counts[1] if known else None,
            cached=counts[2] if known else None,
            reasoning=counts[3] if known else None,
            total=counts[0] + counts[1] if known else None,
        ),
        llm_calls=row.llm_calls,
        tool_calls=row.tool_calls,
        started_at=row.started_at,
        completed_at=row.completed_at,
    )


def run_judge(run: Any) -> EvaluationModelConfig:
    """The judge one persisted run was created with."""
    return EvaluationModelConfig(
        model_id=run.judge_model_id, reasoning=ReasoningConfig.model_validate(run.judge_reasoning)
    )


def latest_candidate_attempts(questions: Iterable[EvaluationQuestion]) -> list[EvaluationCandidateAttempt]:
    """The latest attempt of every question/candidate slot, in question and candidate order."""
    latest: dict[tuple[str, int], EvaluationCandidateAttempt] = {}
    for question in questions:
        for attempt in question.candidate_attempts:
            slot = (cast(str, question.id), cast(int, attempt.candidate_position))
            if slot not in latest or attempt.attempt_number > latest[slot].attempt_number:
                latest[slot] = attempt
    return list(latest.values())


def failed_candidate_attempts(
    questions: Iterable[EvaluationQuestion], *, include_unknown: bool
) -> list[EvaluationCandidateAttempt]:
    """Latest execution failures and answers whose latest judge completed with a fail verdict."""
    statuses = {"failed", "unknown"} if include_unknown else {"failed"}
    targets = []
    for attempt in latest_candidate_attempts(questions):
        if attempt.status in statuses:
            targets.append(attempt)
        elif cast(str, attempt.status) == "completed":
            judge = max(attempt.judge_attempts, key=lambda item: item.attempt_number, default=None)
            if (
                judge is not None
                and judge.status == "completed"
                and judge.verdict
                and judge.verdict["verdict"] == "fail"
            ):
                targets.append(attempt)
    return targets


def rejudge_candidate_attempts(
    questions: Iterable[EvaluationQuestion], *, only_verdict: EvaluationVerdict | None
) -> list[EvaluationCandidateAttempt]:
    """The latest slot attempts a re-judge judges again: every completed one, or those with ``only_verdict``.

    An attempt's verdict is its latest judge's verdict, the one the report scores.
    """
    targets = []
    for attempt in latest_candidate_attempts(questions):
        if cast(str, attempt.status) != "completed":
            continue
        if only_verdict is not None:
            verdict = max(
                attempt.judge_attempts,
                key=lambda judge: judge.attempt_number,
                default=None,
            )
            if verdict is None or verdict.status != "completed" or not verdict.verdict:
                continue
            if verdict.verdict["verdict"] != only_verdict:
                continue
        targets.append(attempt)
    return targets


def build_evaluation_run_report(run: EvaluationRun, measures: Mapping[str, _AttemptMeasures]) -> EvaluationRunReport:
    """Report quality per original question/candidate slot, and ledger spend and execution time per attempt."""
    attempts_by_slot: dict[tuple[int, str], list[EvaluationCandidateAttempt]] = {}
    attempts_by_position: dict[int, list[EvaluationCandidateAttempt]] = {}
    question_reports: list[EvaluationQuestionReport] = []
    run_measures: list[_AttemptMeasures] = []
    for question in run.questions:
        question_measures: list[_AttemptMeasures] = []
        for attempt in question.candidate_attempts:
            question_measures.append(measures[attempt.id])
            question_measures.extend(measures[judge.id] for judge in attempt.judge_attempts)
            attempts_by_slot.setdefault((attempt.candidate_position, question.id), []).append(attempt)
            attempts_by_position.setdefault(attempt.candidate_position, []).append(attempt)
        run_measures.extend(question_measures)
        question_reports.append(
            EvaluationQuestionReport(
                question_id=question.id,
                position=question.position,
                total_cost=_coverage_metric(
                    map(_spend, question_measures), unit="usd_total", provenance="usage_ledger"
                ),
                total_execution_time=_coverage_metric(
                    map(_execution_time, question_measures), unit="seconds_total", provenance="execution_metrics"
                ),
            )
        )

    planned_attempts = 0
    eligible_attempts = 0
    scoring_judges: list[EvaluationModelConfig] = []
    candidates: list[EvaluationCandidateReport] = []
    for candidate_position in sorted({position for position, _ in attempts_by_slot}):
        slots = []
        for question in run.questions:
            question_attempts = attempts_by_slot.get((candidate_position, question.id))
            if question_attempts:
                slots.append((question, max(question_attempts, key=lambda item: item.attempt_number)))
        planned_count = len(slots)
        if not planned_count:
            continue

        scored: list[tuple[EvaluationCandidateAttempt, str]] = []
        for _question, attempt in slots:
            judge = max(attempt.judge_attempts, key=lambda item: item.attempt_number, default=None)
            if (
                attempt.status == "completed"
                and judge is not None
                and judge.status == "completed"
                and judge.verdict
                and judge.verdict.get("verdict") in {"pass", "fail"}
            ):
                scored.append((attempt, judge.verdict["verdict"]))
                config = EvaluationModelConfig(
                    model_id=judge.model_id, reasoning=ReasoningConfig.model_validate(judge.reasoning)
                )
                if config not in scoring_judges:
                    scoring_judges.append(config)

        passed_count = sum(verdict == "pass" for _, verdict in scored)
        failed_count = sum(verdict == "fail" for _, verdict in scored)
        scored_count = len(scored)
        has_active_attempts = any(
            attempt.status in {"pending", "running"}
            or any(judge.status in {"pending", "running"} for judge in attempt.judge_attempts)
            for attempt in attempts_by_position[candidate_position]
        )
        planned_success = EvaluationReportMetric(
            value=passed_count / planned_count if not has_active_attempts else None,
            unit="ratio",
            status="available" if not has_active_attempts else "incomplete",
            numerator=float(passed_count) if not has_active_attempts else None,
            denominator=planned_count,
            covered_attempts=scored_count,
            total_attempts=planned_count,
            provenance="judge_verdicts",
            reason="Evaluation attempts are still running."
            if has_active_attempts
            else None
            if scored_count == planned_count
            else "Unscored slots remain in the planned denominator and do not count as successes.",
        )
        conditional_accuracy = EvaluationReportMetric(
            value=passed_count / scored_count if scored_count else None,
            unit="ratio",
            status="available" if scored_count else "incomplete" if has_active_attempts else "unavailable",
            numerator=float(passed_count) if scored_count else None,
            denominator=scored_count or None,
            covered_attempts=scored_count,
            total_attempts=planned_count,
            provenance="judge_verdicts",
            reason=None if scored_count else "No completed judge verdicts.",
        )
        scoring_coverage = EvaluationReportMetric(
            value=scored_count / planned_count if not has_active_attempts else None,
            unit="ratio",
            status="available" if not has_active_attempts else "incomplete",
            numerator=float(scored_count) if not has_active_attempts else None,
            denominator=planned_count,
            covered_attempts=scored_count,
            total_attempts=planned_count,
            provenance="judge_verdicts",
            reason=None if not has_active_attempts else "Evaluation attempts are still running.",
        )

        candidate_measures = [measures[attempt.id] for attempt in attempts_by_position[candidate_position]]
        first_attempt = slots[0][1]
        candidate_eligible = sum(attempt.status in {"completed", "failed"} for _, attempt in slots)
        candidates.append(
            EvaluationCandidateReport(
                candidate_position=candidate_position,
                agent_id=first_attempt.agent_id,
                model_id=first_attempt.model_id,
                reasoning=ReasoningConfig.model_validate(first_attempt.reasoning),
                planned_attempts=planned_count,
                eligible_attempts=candidate_eligible,
                scored_attempts=scored_count,
                passed_attempts=passed_count,
                failed_attempts=failed_count,
                planned_task_success=planned_success,
                conditional_accuracy=conditional_accuracy,
                scoring_coverage=scoring_coverage,
                cost=_coverage_metric(
                    map(_spend, candidate_measures),
                    unit="usd_per_candidate_execution",
                    provenance="usage_ledger",
                    empty_reason="No candidate executions were recorded.",
                ),
                latency=_coverage_metric(
                    (
                        _Contribution(
                            item.metrics_gap, Decimal(item.root_duration_ms) / 1000, item.successful_root_duration_rows
                        )
                        for item in candidate_measures
                    ),
                    unit="seconds_per_completed_attempt",
                    provenance="execution_metrics",
                    empty_reason="No successful root execution durations are available.",
                ),
                tokens=_coverage_metric(
                    (
                        _Contribution(
                            item.metrics_gap, Decimal(item.total_tokens), int(item.conversation_id is not None)
                        )
                        for item in candidate_measures
                    ),
                    unit="tokens_per_candidate_execution",
                    provenance="execution_metrics",
                    empty_reason="No candidate execution metrics are available.",
                ),
            )
        )
        planned_attempts += planned_count
        eligible_attempts += candidate_eligible

    return EvaluationRunReport(
        run_id=run.id,
        status=run.status,
        max_cost_usd=run.max_cost_usd,
        judge=run_judge(run),
        scoring_judges=scoring_judges,
        planned_attempts=planned_attempts,
        eligible_attempts=eligible_attempts,
        total_cost=_coverage_metric(map(_spend, run_measures), unit="usd_total", provenance="usage_ledger"),
        total_execution_time=_coverage_metric(
            map(_execution_time, run_measures), unit="seconds_total", provenance="execution_metrics"
        ),
        questions=question_reports,
        candidates=candidates,
    )


class EvaluationQuestionSetNotFoundError(LookupError):
    """The requested question set is not owned by the caller."""


class EvaluationQuestionSetConflictError(ValueError):
    """The set no longer matches the version used to prepare an edit."""


def _next_question_set_revision(previous: datetime) -> datetime:
    return max(utc_now_naive(), previous + timedelta(microseconds=1))


class EvaluationRunService:
    """Own evaluation-run persistence without owning agent execution."""

    @staticmethod
    def _new_id(prefix: str) -> str:
        return f"{prefix}_{uuid.uuid4().hex[:24]}"

    @staticmethod
    def _principal_snapshot(principal: AuthenticatedPrincipal) -> dict[str, object]:
        return principal.model_dump(
            mode="json",
            exclude_computed_fields=True,
            exclude={"admin_tenant_name", "runtime_budget_context"},
        )

    @staticmethod
    def _fingerprint(value: dict[str, Any]) -> str:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    async def get_request_receipt(
        *, caller: AuthenticatedPrincipal, idempotency_key: str
    ) -> EvaluationRequestReceipt | None:
        async with (await get_database()).async_session_factory() as session:
            return await session.scalar(
                select(EvaluationRequestReceipt).where(
                    EvaluationRequestReceipt.tenant_id == caller.tenant_name,
                    EvaluationRequestReceipt.owner_user_id == caller.user_id,
                    EvaluationRequestReceipt.idempotency_key == idempotency_key,
                )
            )

    @staticmethod
    async def cancel_request(*, caller: AuthenticatedPrincipal, idempotency_key: str) -> str | None:
        """Commit cancellation intent before touching the job; late creates cannot publish work."""
        async with (await get_database()).async_session_factory() as session, session.begin():
            return await session.scalar(
                pg_insert(EvaluationRequestReceipt)
                .values(
                    tenant_id=caller.tenant_name,
                    owner_user_id=caller.user_id,
                    idempotency_key=idempotency_key,
                    cancel_requested=True,
                )
                .on_conflict_do_update(
                    index_elements=["tenant_id", "owner_user_id", "idempotency_key"],
                    set_={"cancel_requested": True},
                )
                .returning(EvaluationRequestReceipt.run_id)
            )

    @staticmethod
    async def find_run_by_request_key(
        *, caller: AuthenticatedPrincipal, idempotency_key: str, request_fingerprint: str | None = None
    ) -> str | None:
        retained = await EvaluationRunService.get_request_receipt(caller=caller, idempotency_key=idempotency_key)
        if retained is None:
            return None
        if retained.run_id is None and retained.cancel_requested:
            raise ValueError("The evaluation request was cancelled; its request key cannot be reused")
        if request_fingerprint is not None and retained.request_fingerprint != request_fingerprint:
            raise ValueError("Idempotency-Key was already used for a different evaluation request")
        if retained.run_id is None:
            raise ValueError("The accepted evaluation was removed; its request key cannot be reused")
        return retained.run_id

    @staticmethod
    async def _existing_job_config(
        *, caller: AuthenticatedPrincipal, idempotency_key: str, request_fingerprint: str
    ) -> dict[str, Any] | None:
        job = await find_job_by_idempotency_key(
            user_id=caller.user_id,
            tenant_id=caller.tenant_name,
            idempotency_key=idempotency_key,
        )
        if job is None:
            return None
        config = job["metadata"]["config"]
        if config["request_fingerprint"] != request_fingerprint:
            raise ValueError("Idempotency-Key was already used for a different evaluation request")
        return config

    @staticmethod
    async def _existing_work_item_id(
        *,
        caller: AuthenticatedPrincipal,
        idempotency_key: str,
        request_fingerprint: str,
        item_key: str,
    ) -> str | None:
        config = await EvaluationRunService._existing_job_config(
            caller=caller,
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
        )
        if config is None:
            return None
        if config.get("result_item_key") != item_key:
            raise RuntimeError(f"Existing evaluation job has invalid {item_key} work")
        result_id = config.get("result_id")
        if not isinstance(result_id, str) or not result_id:
            raise RuntimeError("Existing evaluation job is missing its result ID")
        return result_id

    @staticmethod
    async def _enqueue_work(
        session: Any,
        *,
        job_id: str,
        run_id: str,
        execution_principal: AuthenticatedPrincipal,
        work_items: Sequence[dict[str, str]],
        idempotency_key: str,
        request_fingerprint: str,
        bulk_kind: EvaluationBulkKind | None = None,
    ) -> None:
        budget_context = execution_principal.runtime_budget_context
        if budget_context is None:
            raise ValueError("Evaluation work requires the caller's budget context")
        await create_job_in_session(
            session,
            job_id=job_id,
            user_id=execution_principal.user_id,
            items=list(work_items),
            metadata=JobMetadata(
                operation="evaluation_run",
                tenant_id=execution_principal.tenant_name,
                idempotency_key=idempotency_key,
                config={
                    "run_id": run_id,
                    "principal": EvaluationRunService._principal_snapshot(execution_principal),
                    "request_fingerprint": request_fingerprint,
                    **(
                        {"bulk_kind": bulk_kind, "result_ids": [next(iter(item.values())) for item in work_items]}
                        if bulk_kind is not None
                        else {
                            "result_item_key": next(iter(work_items[0])),
                            "result_id": next(iter(work_items[0].values())),
                        }
                        if len(work_items) == 1
                        else {}
                    ),
                },
                budget_context=budget_context.model_dump(mode="json", by_alias=True),
                model_policy_overlay=capture_runtime_model_policy_overlay(execution_principal),
                runtime_scope_snapshot=RuntimeScopeSnapshot.capture(execution_principal),
            ),
        )

    @staticmethod
    async def _locked_run(session: Any, *, run_id: str) -> EvaluationRun:
        run = await session.scalar(select(EvaluationRun).where(EvaluationRun.id == run_id).with_for_update())
        if run is None:
            raise ValueError(f"Evaluation run '{run_id}' was not found")
        return run

    @staticmethod
    async def _owned_candidate(session: Any, *, run_id: str, attempt_id: str) -> EvaluationCandidateAttempt:
        attempt = await session.scalar(
            select(EvaluationCandidateAttempt)
            .join(EvaluationQuestion, EvaluationQuestion.id == EvaluationCandidateAttempt.question_id)
            .where(EvaluationQuestion.run_id == run_id, EvaluationCandidateAttempt.id == attempt_id)
            .with_for_update()
        )
        if attempt is None:
            raise ValueError(f"Evaluation candidate attempt '{attempt_id}' was not found in run '{run_id}'")
        return attempt

    @staticmethod
    async def _owned_judge(session: Any, *, run_id: str, judge_attempt_id: str) -> EvaluationJudgeAttempt:
        judge = await session.scalar(
            select(EvaluationJudgeAttempt)
            .join(
                EvaluationCandidateAttempt, EvaluationCandidateAttempt.id == EvaluationJudgeAttempt.candidate_attempt_id
            )
            .join(EvaluationQuestion, EvaluationQuestion.id == EvaluationCandidateAttempt.question_id)
            .where(EvaluationQuestion.run_id == run_id, EvaluationJudgeAttempt.id == judge_attempt_id)
            .with_for_update()
        )
        if judge is None:
            raise ValueError(f"Evaluation judge attempt '{judge_attempt_id}' was not found in run '{run_id}'")
        return judge

    @staticmethod
    async def _require_processing_claim(session: Any, ownership: BatchJobOwnership) -> None:
        result = await session.scalar(
            text(
                """
                SELECT id
                FROM batch_jobs
                WHERE id = :job_id
                  AND status = 'processing'
                  AND claim_token = :claim_token
                  AND claim_generation = :claim_generation
                  AND claim_owner_id = :claim_owner_id
                FOR UPDATE
                """
            ),
            {
                "job_id": ownership.job_id,
                "claim_token": ownership.token,
                "claim_generation": ownership.generation,
                "claim_owner_id": ownership.owner_id,
            },
        )
        if result is None:
            raise BatchJobClaimLost(f"Evaluation worker no longer owns batch job {ownership.job_id!r}")

    @staticmethod
    async def _owns_failed_generation(session: Any, *, job_id: str, claim_generation: int) -> bool:
        result = await session.scalar(
            text(
                """
                SELECT id
                FROM batch_jobs
                WHERE id = :job_id
                  AND status = 'failed'
                  AND claim_generation = :claim_generation
                FOR UPDATE
                """
            ),
            {"job_id": job_id, "claim_generation": claim_generation},
        )
        return result is not None

    @staticmethod
    async def _transition_run_attempts(
        session: Any,
        *,
        run_id: str,
        from_status: Literal["pending", "running"],
        to_status: Literal["not_run", "unknown"],
        candidate_error: str,
        judge_error: str,
        now: datetime,
    ) -> None:
        """Move every candidate and judge attempt of a run from one status to a terminal one."""
        error_category = "unknown_outcome" if to_status == "unknown" else None
        question_ids = select(EvaluationQuestion.id).where(EvaluationQuestion.run_id == run_id)
        await session.execute(
            update(EvaluationCandidateAttempt)
            .where(
                EvaluationCandidateAttempt.question_id.in_(question_ids),
                EvaluationCandidateAttempt.status == from_status,
            )
            .values(status=to_status, error=candidate_error, error_category=error_category, updated_at=now)
        )
        await session.execute(
            update(EvaluationJudgeAttempt)
            .where(
                EvaluationJudgeAttempt.candidate_attempt_id.in_(
                    select(EvaluationCandidateAttempt.id).where(
                        EvaluationCandidateAttempt.question_id.in_(question_ids)
                    )
                ),
                EvaluationJudgeAttempt.status == from_status,
            )
            .values(status=to_status, error=judge_error, error_category=error_category, updated_at=now)
        )

    @staticmethod
    def _require_rerunnable(run: EvaluationRun) -> None:
        run_status = cast(str, run.status)
        if run_status in {"queued", "running"}:
            raise ValueError("An evaluation rerun cannot be queued while its run is active")
        if run_status == "cancelled":
            raise ValueError("A cancelled evaluation run is final and cannot be rerun")

    @staticmethod
    async def _refresh_run_status(session: Any, run: EvaluationRun) -> None:
        if run.status in {"cancelled", "failed"}:
            return
        active_candidate = await session.scalar(
            select(EvaluationCandidateAttempt.id)
            .join(EvaluationQuestion, EvaluationQuestion.id == EvaluationCandidateAttempt.question_id)
            .where(EvaluationQuestion.run_id == run.id, EvaluationCandidateAttempt.status.in_(("pending", "running")))
            .limit(1)
        )
        active_judge = await session.scalar(
            select(EvaluationJudgeAttempt.id)
            .join(
                EvaluationCandidateAttempt, EvaluationCandidateAttempt.id == EvaluationJudgeAttempt.candidate_attempt_id
            )
            .join(EvaluationQuestion, EvaluationQuestion.id == EvaluationCandidateAttempt.question_id)
            .where(EvaluationQuestion.run_id == run.id, EvaluationJudgeAttempt.status.in_(("pending", "running")))
            .limit(1)
        )
        run.status = "running" if active_candidate is not None or active_judge is not None else "completed"
        if cast(str, run.status) == "completed":
            run.active_job_id = None
        run.updated_at = utc_now_naive()

    @staticmethod
    async def count_questions(*, question_set_ids: Sequence[str]) -> int:
        """Count the questions a run over these sets would snapshot, without creating it."""
        count = 0
        database_question_set_ids = []
        for question_set_id in question_set_ids:
            packaged = find_packaged_question_set(question_set_id)
            if packaged is not None:
                for question in packaged.questions:
                    environment = (
                        question.eval_environment
                        if question.eval_environment is not None
                        else packaged.eval_environment
                    )
                    if environment is not None:
                        eval_environment_registry.require(environment)
                count += len(packaged.questions)
            else:
                database_question_set_ids.append(question_set_id)
        if not database_question_set_ids:
            return count
        async with (await get_database()).async_session_factory() as session:
            rows = (
                await session.execute(
                    select(
                        EvaluationQuestionSet.id,
                        func.count(EvaluationQuestionSetItem.id),
                        func.array_agg(
                            func.coalesce(
                                EvaluationQuestionSetItem.eval_environment, EvaluationQuestionSet.eval_environment
                            )
                        ),
                    )
                    .outerjoin(EvaluationQuestionSetItem)
                    .where(EvaluationQuestionSet.id.in_(database_question_set_ids))
                    .group_by(EvaluationQuestionSet.id)
                )
            ).all()
        counts = {row[0]: row[1] for row in rows}
        missing = next((item for item in database_question_set_ids if item not in counts), None)
        if missing is not None:
            raise EvaluationQuestionSetNotFoundError(missing)
        for row in rows:
            for environment in set(row[2]):
                if environment is not None:
                    eval_environment_registry.require(environment)
        return count + sum(counts.values())

    @staticmethod
    async def create_run(
        *,
        question_set_ids: Sequence[str],
        agent_id: str,
        candidates: Sequence[EvaluationModelConfig],
        judge_agent_id: str,
        judge: EvaluationModelConfig,
        execution_principal: AuthenticatedPrincipal,
        idempotency_key: str,
        name: str | None = None,
        max_cost_usd: Decimal | None = None,
        snapshot_questions: Sequence[EvaluationQuestionInput] | None = None,
        source_evaluation: dict[str, Any] | None = None,
        record_agent_configuration: bool = False,
        agent_configuration: dict[str, Any] | None = None,
        repeat_questions: int = 1,
    ) -> str:
        """Create one run and its complete question-model attempt matrix.

        ``max_cost_usd`` caps every provider call the run makes, candidate and
        judge, including reruns; ``None`` leaves only the monthly caps.
        """
        from framework.services.skill_draft_preview_service import SkillPreviewReplay, preview_plan

        skill_preview = preview_plan(agent_configuration)
        if (
            (not question_set_ids and skill_preview is None)
            or not agent_id
            or not candidates
            or not judge_agent_id
            or not judge.model_id
        ):
            raise ValueError("Evaluation run must contain at least one question set, one agent, and one model")
        if type(repeat_questions) is not int or not 1 <= repeat_questions <= 5:
            raise ValueError("Evaluation trials per question must be an integer from 1 to 5")
        if repeat_questions > 1 and (max_cost_usd is None or max_cost_usd <= 0):
            raise ValueError("Repeated evaluation trials require a positive shared run cap")
        if len(set(question_set_ids)) != len(question_set_ids):
            raise ValueError("Evaluation run question sets must not contain duplicates")

        if skill_preview is not None and (
            skill_preview.actor_user_id != execution_principal.user_id
            or skill_preview.source.agent_id != agent_id
            or skill_preview.max_cost_usd != max_cost_usd
            or len(candidates) != 2
            or repeat_questions != 1
            or snapshot_questions is None
            or len(snapshot_questions) != len(skill_preview.cases)
        ):
            raise ValueError("Skill preview work does not match its accepted source, cases, actor and cap")
        configuration_keys = [
            json.dumps(
                {
                    "model": c.model_id,
                    "reasoning": c.reasoning.model_dump(mode="json"),
                    "overrides": c.request_overrides,
                    **(
                        {"skill_preview": skill_preview.source.content_sha256}
                        if skill_preview is not None and index == 1
                        else {}
                    ),
                },
                sort_keys=True,
            )
            for index, c in enumerate(candidates)
        ]
        if len(configuration_keys) != len(set(configuration_keys)):
            raise ValueError("Evaluation candidates must have distinct configurations")

        packaged_question_sets = {
            question_set_id: question_set
            for question_set_id in question_set_ids
            if snapshot_questions is None and (question_set := find_packaged_question_set(question_set_id)) is not None
        }
        database_question_set_ids = [
            question_set_id
            for question_set_id in question_set_ids
            if snapshot_questions is None and not question_set_id.startswith("packaged:")
        ]

        now = utc_now_naive()
        run_id = EvaluationRunService._new_id("eval")
        job_id = EvaluationRunService._new_id("evaljob")
        job_key = f"evaluation:create:{idempotency_key}"
        fingerprint = EvaluationRunService._fingerprint(
            {
                **({"name": name} if name is not None else {}),
                "question_set_ids": list(question_set_ids),
                "agent_id": agent_id,
                "candidates": [
                    {
                        "model_id": candidate.model_id,
                        "reasoning": candidate.reasoning.model_dump(mode="json"),
                        **(
                            {"request_overrides": candidate.request_overrides}
                            if candidate.request_overrides is not None
                            else {}
                        ),
                        **({"label": candidate.label} if candidate.label is not None else {}),
                    }
                    for candidate in candidates
                ],
                "judge_agent_id": judge_agent_id,
                "judge": {
                    "model_id": judge.model_id,
                    "reasoning": judge.reasoning.model_dump(mode="json"),
                    **({"request_overrides": judge.request_overrides} if judge.request_overrides is not None else {}),
                },
                "max_cost_usd": str(max_cost_usd) if max_cost_usd is not None else None,
                **({"repeat_questions": repeat_questions} if repeat_questions != 1 else {}),
                **(
                    {"snapshot_questions": [q.model_dump(mode="json") for q in snapshot_questions]}
                    if snapshot_questions is not None
                    else {}
                ),
                **({"source_evaluation": source_evaluation} if source_evaluation is not None else {}),
                **({"record_agent_configuration": True} if record_agent_configuration else {}),
                **(
                    {
                        "agent_configuration": {
                            key: value
                            for key, value in agent_configuration.items()
                            if key
                            in {
                                "agent_id",
                                "fingerprint",
                                "baseline_run_id",
                                "purpose",
                                "source_run_id",
                                "source_candidate_position",
                                "promotion_session_id",
                                "promotion_receipt_id",
                                "promotion_request_id",
                                "promotion_judge_contract_sha256",
                                "skill_preview",
                            }
                        }
                    }
                    if agent_configuration is not None
                    else {}
                ),
            }
        )
        retained_run_id = await EvaluationRunService.find_run_by_request_key(
            caller=execution_principal, idempotency_key=idempotency_key, request_fingerprint=fingerprint
        )
        if retained_run_id is not None:
            return retained_run_id
        existing = await EvaluationRunService._existing_job_config(
            caller=execution_principal,
            idempotency_key=job_key,
            request_fingerprint=fingerprint,
        )
        if existing is not None:
            existing_run_id = existing["run_id"]
            if not isinstance(existing_run_id, str) or not existing_run_id:
                raise RuntimeError("Existing evaluation job is missing its run ID")
            return existing_run_id

        if agent_configuration is not None:
            saved = EvaluationAgentConfiguration.model_validate(agent_configuration)
            if saved.agent_id != agent_id:
                raise ValueError("The saved configuration belongs to a different agent")
            await require_configuration_fingerprint(
                agent_id, execution_principal.user_id, saved.fingerprint, snapshot=True
            )
            agent_configuration = saved.model_dump(mode="json")
        elif record_agent_configuration:
            saved = await capture_configuration(agent_id, execution_principal.user_id)
            if source_evaluation is not None:
                saved = saved.model_copy(
                    update={
                        "purpose": "validation"
                        if source_evaluation.get("validation_question_set_ids")
                        else "comparison",
                        "source_run_id": source_evaluation["run_id"],
                    }
                )
            agent_configuration = saved.model_dump(mode="json")
        if source_evaluation is not None and (record_agent_configuration or agent_configuration is not None):
            await require_configuration_fingerprint(
                agent_id,
                execution_principal.user_id,
                source_evaluation.get("source_config_fingerprint"),
            )

        try:
            async with (await get_database()).async_session_factory() as session, session.begin():
                if skill_preview is not None:
                    from framework.services.skill_draft_preview_service import accept_preview

                    await accept_preview(session, run_id=run_id, plan=skill_preview)
                question_sets = (
                    list(
                        await session.scalars(
                            select(EvaluationQuestionSet)
                            .where(EvaluationQuestionSet.id.in_(database_question_set_ids))
                            .options(selectinload(EvaluationQuestionSet.questions))
                            .with_for_update()
                        )
                    )
                    if database_question_set_ids
                    else []
                )
                question_sets_by_id = {question_set.id: question_set for question_set in question_sets}
                missing_question_set_id = next(
                    (
                        question_set_id
                        for question_set_id in question_set_ids
                        if snapshot_questions is None
                        and question_set_id not in question_sets_by_id
                        and question_set_id not in packaged_question_sets
                    ),
                    None,
                )
                if missing_question_set_id is not None:
                    raise EvaluationQuestionSetNotFoundError(missing_question_set_id)
                run = EvaluationRun(
                    id=run_id,
                    name=name,
                    owner_user_id=execution_principal.user_id,
                    status="queued",
                    active_job_id=job_id,
                    question_set_ids=list(question_set_ids),
                    source_evaluation=source_evaluation,
                    agent_configuration=agent_configuration,
                    max_cost_usd=max_cost_usd,
                    judge_model_id=judge.model_id,
                    judge_reasoning=judge.reasoning.model_dump(mode="json"),
                    judge_request_overrides=judge.request_overrides,
                    created_at=now,
                    updated_at=now,
                )
                session.add(run)

                question_rows = []
                for question_set_id in question_set_ids if snapshot_questions is None else [None]:
                    packaged = packaged_question_sets.get(question_set_id)
                    if snapshot_questions is not None:
                        eval_environment = None
                        inputs = snapshot_questions
                    elif packaged is not None:
                        eval_environment = packaged.eval_environment
                        inputs = packaged.questions
                    else:
                        question_set = question_sets_by_id[question_set_id]
                        eval_environment = cast(str | None, question_set.eval_environment)
                        inputs = [
                            EvaluationQuestionInput(
                                turns=item.turns,
                                scenario_id=item.scenario_id,
                                eval_environment=item.eval_environment,
                                tool_mocks=item.tool_mocks,
                                tool_effects_mode=item.tool_effects_mode,
                            )
                            for item in question_set.questions
                        ]
                    for item in inputs:
                        environment = item.eval_environment if item.eval_environment is not None else eval_environment
                        if environment is not None:
                            eval_environment_registry.require(environment)
                        question_rows.append(
                            EvaluationQuestion(
                                id=EvaluationRunService._new_id("question"),
                                run_id=run_id,
                                position=len(question_rows),
                                turns=_turn_rows(item.turns),
                                scenario_id=item.scenario_id,
                                eval_environment=environment,
                                tool_mocks=[mock.model_dump(mode="json") for mock in item.tool_mocks],
                                tool_effects_mode=item.tool_effects_mode,
                            )
                        )
                if not question_rows:
                    raise ValueError("Selected question sets contain no questions")
                if repeat_questions > 1:
                    if len(question_rows) * repeat_questions * len(candidates) > 1000:
                        raise ValueError("Repeated evaluations support at most 1000 question/model samples")
                    question_rows = [
                        EvaluationQuestion(
                            id=EvaluationRunService._new_id("question"),
                            run_id=run_id,
                            position=position * repeat_questions + trial,
                            turns=question.turns,
                            scenario_id=question.scenario_id,
                            eval_environment=question.eval_environment,
                            tool_mocks=question.tool_mocks,
                            tool_effects_mode=question.tool_effects_mode,
                        )
                        for position, question in enumerate(question_rows)
                        for trial in range(repeat_questions)
                    ]
                validation_sources: set[str] = set()
                if agent_configuration is not None and agent_configuration.get("purpose") == "validation":
                    validation_sources.update(
                        agent_configuration[key]
                        for key in ("source_run_id", "baseline_run_id")
                        if agent_configuration.get(key) is not None
                    )
                if source_evaluation is not None and source_evaluation.get("validation_question_set_ids"):
                    validation_sources.add(source_evaluation["run_id"])
                if validation_sources:
                    previous_turns = (
                        await session.scalars(
                            select(EvaluationQuestion.turns).where(EvaluationQuestion.run_id.in_(validation_sources))
                        )
                    ).all()

                    def question_texts(turns: list[dict[str, Any]]) -> tuple[str, ...]:
                        return tuple(" ".join(turn["question"].split()).casefold() for turn in turns)

                    prior_questions = {question_texts(turns) for turns in previous_turns}
                    if any(question_texts(cast(Any, question.turns)) in prior_questions for question in question_rows):
                        raise ValueError(
                            "These questions were already used in this comparison; "
                            "choose different validation questions"
                        )
                session.add_all(question_rows)
                await session.flush()

                candidate_rows = [
                    EvaluationCandidateAttempt(
                        id=EvaluationRunService._new_id("attempt"),
                        question_id=question.id,
                        agent_id=agent_id,
                        model_id=candidate.model_id,
                        reasoning=candidate.reasoning.model_dump(mode="json"),
                        request_overrides=candidate.request_overrides,
                        label=candidate.label,
                        candidate_position=candidate_position,
                        attempt_number=1,
                        status="pending",
                        created_at=now,
                        updated_at=now,
                    )
                    for question in question_rows
                    for candidate_position, candidate in enumerate(candidates)
                ]
                session.add_all(candidate_rows)
                await session.flush()
                judge_rows = [
                    EvaluationJudgeAttempt(
                        id=EvaluationRunService._new_id("judge"),
                        candidate_attempt_id=attempt.id,
                        judge_agent_id=judge_agent_id,
                        model_id=judge.model_id,
                        reasoning=judge.reasoning.model_dump(mode="json"),
                        attempt_number=1,
                        status="pending",
                        created_at=now,
                        updated_at=now,
                    )
                    for attempt in candidate_rows
                ]
                session.add_all(judge_rows)
                await EvaluationRunService._enqueue_work(
                    session,
                    job_id=job_id,
                    run_id=run_id,
                    execution_principal=execution_principal,
                    work_items=[{"candidate_attempt_id": attempt.id} for attempt in candidate_rows],
                    idempotency_key=job_key,
                    request_fingerprint=fingerprint,
                )
        except SkillPreviewReplay as replay:
            return replay.run_id
        except IntegrityError as exc:
            retained_run_id = await EvaluationRunService.find_run_by_request_key(
                caller=execution_principal, idempotency_key=idempotency_key, request_fingerprint=fingerprint
            )
            if retained_run_id is not None:
                return retained_run_id
            existing = await EvaluationRunService._existing_job_config(
                caller=execution_principal,
                idempotency_key=job_key,
                request_fingerprint=fingerprint,
            )
            if existing is None:
                raise
            existing_run_id = existing["run_id"]
            if not isinstance(existing_run_id, str) or not existing_run_id:
                raise RuntimeError("Existing evaluation job is missing its run ID") from exc
            return existing_run_id

        return run_id

    @staticmethod
    async def create_question_set(*, owner_user_id: str, question_set: EvaluationQuestionSetInput) -> str:
        """Persist one reusable question set and its ordered contents."""
        return (
            await EvaluationRunService.create_question_sets(owner_user_id=owner_user_id, question_sets=[question_set])
        )[0]

    @staticmethod
    async def create_question_sets(
        *, owner_user_id: str, question_sets: Sequence[EvaluationQuestionSetInput]
    ) -> list[str]:
        """Persist multiple reusable question sets in one transaction."""
        if not question_sets or any(
            not question_set.name or not question_set.questions for question_set in question_sets
        ):
            raise ValueError("Evaluation question sets must contain a name and at least one question")

        now = utc_now_naive()
        question_set_ids = [EvaluationRunService._new_id("question_set") for _ in question_sets]
        async with (await get_database()).async_session_factory() as session, session.begin():
            session.add_all(
                EvaluationQuestionSet(
                    id=question_set_id,
                    owner_user_id=owner_user_id,
                    name=question_set.name,
                    eval_environment=question_set.eval_environment,
                    created_at=now,
                    updated_at=now,
                    questions=[
                        EvaluationQuestionSetItem(
                            id=EvaluationRunService._new_id("question_set_item"),
                            position=position,
                            turns=_turn_rows(item.turns),
                            scenario_id=item.scenario_id,
                            eval_environment=item.eval_environment,
                            tool_mocks=[mock.model_dump(mode="json") for mock in item.tool_mocks],
                            tool_effects_mode=item.tool_effects_mode,
                        )
                        for position, item in enumerate(question_set.questions)
                    ],
                )
                for question_set_id, question_set in zip(question_set_ids, question_sets, strict=True)
            )
        return question_set_ids

    @staticmethod
    async def get_question_set(*, question_set_id: str) -> EvaluationQuestionSet | None:
        database = await get_database()
        async with database.async_session_factory() as session:
            return await session.scalar(
                select(EvaluationQuestionSet)
                .where(EvaluationQuestionSet.id == question_set_id)
                .options(selectinload(EvaluationQuestionSet.questions))
            )

    @staticmethod
    async def list_question_sets(*, limit: int, offset: int) -> tuple[list[EvaluationQuestionSet], int]:
        database = await get_database()
        async with database.async_session_factory() as session:
            total = int(await session.scalar(select(func.count()).select_from(EvaluationQuestionSet)) or 0)
            result = await session.scalars(
                select(EvaluationQuestionSet)
                .options(selectinload(EvaluationQuestionSet.questions))
                .order_by(EvaluationQuestionSet.updated_at.desc(), EvaluationQuestionSet.id.desc())
                .limit(limit)
                .offset(offset)
            )
            return list(result), total

    @staticmethod
    async def page_question_sets(
        *, limit: int, after: tuple[datetime, str] | None = None
    ) -> list[EvaluationQuestionSet]:
        database = await get_database()
        statement = select(EvaluationQuestionSet).options(selectinload(EvaluationQuestionSet.questions))
        if after is not None:
            statement = statement.where(tuple_(EvaluationQuestionSet.created_at, EvaluationQuestionSet.id) < after)
        statement = statement.order_by(EvaluationQuestionSet.created_at.desc(), EvaluationQuestionSet.id.desc()).limit(
            limit
        )
        async with database.async_session_factory() as session:
            return list(await session.scalars(statement))

    @staticmethod
    async def replace_question_set(
        *, question_set_id: str, question_set: EvaluationQuestionSetInput, expected_updated_at: datetime | None = None
    ) -> EvaluationQuestionSet | None:
        """Replace a set's editable content without changing existing run snapshots."""
        if not question_set.name or not question_set.questions:
            raise ValueError("Evaluation question set must contain a name and at least one question")

        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            existing = await session.scalar(
                select(EvaluationQuestionSet)
                .where(EvaluationQuestionSet.id == question_set_id)
                .options(selectinload(EvaluationQuestionSet.questions))
                .with_for_update()
            )
            if existing is None:
                return None
            revision = cast(datetime, existing.updated_at)
            if expected_updated_at is not None and revision != expected_updated_at:
                raise EvaluationQuestionSetConflictError("The question set changed. Reload it before saving.")

            def policy_key(item: EvaluationQuestionInput | EvaluationQuestionSetItem) -> tuple[str, str]:
                if item.scenario_id is not None:
                    return "scenario", item.scenario_id
                if isinstance(item, EvaluationQuestionInput):
                    turns = _turn_rows(item.turns)
                    mocks = [mock.model_dump(mode="json") for mock in item.tool_mocks]
                else:
                    turns = item.turns
                    mocks = item.tool_mocks
                return "content", EvaluationRunService._fingerprint(
                    {
                        "turns": turns,
                        "eval_environment": item.eval_environment,
                        "tool_mocks": mocks,
                    }
                )

            # Old clients omit the new field. Preserve policy by stable scenario
            # identity, or exact unchanged anonymous content, never by position.
            saved_policies: dict[tuple[str, str], set[Literal["live", "isolated"] | None]] = {}
            for item in existing.questions:
                saved_policies.setdefault(policy_key(item), set()).add(item.tool_effects_mode)
            incoming_keys = {policy_key(item) for item in question_set.questions}
            lost_isolated = any(
                "isolated" in modes and identity not in incoming_keys for identity, modes in saved_policies.items()
            )
            replacement_modes: list[Literal["live", "isolated"] | None] = []
            for item in question_set.questions:
                if item.tool_effects_mode is not None:
                    replacement_modes.append(item.tool_effects_mode)
                    continue
                known = saved_policies.get(policy_key(item))
                if known is not None and len(known) == 1:
                    replacement_modes.append(next(iter(known)))
                elif (known and "isolated" in known) or (known is None and lost_isolated):
                    raise EvaluationQuestionSetConflictError(
                        "An isolated question lost its identity. Keep its scenario_id, choose an explicit tool effects "
                        "mode, or save removal separately before adding a different question."
                    )
                else:
                    replacement_modes.append(None)
            existing.name = question_set.name
            existing.eval_environment = question_set.eval_environment
            existing.updated_at = _next_question_set_revision(revision)
            existing.questions.clear()
            await session.flush()
            existing.questions.extend(
                EvaluationQuestionSetItem(
                    id=EvaluationRunService._new_id("question_set_item"),
                    position=position,
                    turns=_turn_rows(item.turns),
                    scenario_id=item.scenario_id,
                    eval_environment=item.eval_environment,
                    tool_mocks=[mock.model_dump(mode="json") for mock in item.tool_mocks],
                    tool_effects_mode=mode,
                )
                for position, (item, mode) in enumerate(zip(question_set.questions, replacement_modes, strict=True))
            )
            return existing

    @staticmethod
    async def save_question_set_item(
        *,
        question_set_id: str,
        item_id: str,
        question: EvaluationQuestionInput,
        expected_updated_at: datetime,
        create: bool,
        source: DatasetQuestionSource | None = None,
        source_user_id: str | None = None,
    ) -> EvaluationQuestionSet | None:
        """Write one item under the same parent lock used by whole-set replacement."""
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            requested_mode = question.tool_effects_mode
            if source is not None:
                if source_user_id is None:
                    raise ValueError("Dataset source copies require the authenticated actor")
                prepared = await read_dataset_question_source(
                    session,
                    kind=source.kind,
                    conversation_id=source.conversation_id,
                    part_id=source.part_id,
                    user_id=source_user_id,
                    expected_sha256=source.sha256,
                    lock=True,
                )
                if question.scenario_id != prepared.scenario_id and not (
                    question.scenario_id is not None and question.scenario_id.startswith(prepared.scenario_id + "-")
                ):
                    raise DatasetSourceChanged("The copied question does not match its source identity.")
                mocks = prepared.tool_behavior.tool_mocks if prepared.tool_behavior is not None else []
                if question.tool_mocks != mocks:
                    raise DatasetSourceChanged("The copied question must preserve its source's recorded tool mocks.")
                source_mode = prepared.tool_behavior.mode if prepared.tool_behavior is not None else None
                if requested_mode is not None and requested_mode != source_mode:
                    raise DatasetSourceChanged(
                        "The copied question must preserve its source's recorded tool effects mode."
                    )
                requested_mode = source_mode
            existing = await session.scalar(
                select(EvaluationQuestionSet)
                .where(EvaluationQuestionSet.id == question_set_id)
                .options(selectinload(EvaluationQuestionSet.questions))
                .with_for_update()
            )
            if existing is None:
                return None
            revision = cast(datetime, existing.updated_at)
            if revision != expected_updated_at:
                raise EvaluationQuestionSetConflictError("The question set changed. Reload it before saving.")

            item = next((row for row in existing.questions if row.id == item_id), None)
            if (item is None) != create:
                raise EvaluationQuestionSetConflictError("The question is no longer at the expected saved version.")
            if question.scenario_id is not None and any(
                row.id != item_id and row.scenario_id == question.scenario_id for row in existing.questions
            ):
                raise EvaluationQuestionSetConflictError("A question in this set already has that scenario ID.")

            if item is None:
                position = max((row.position for row in existing.questions), default=-1) + 1
                item = EvaluationQuestionSetItem(id=item_id, position=position)
                existing.questions.append(item)
            if source is not None or requested_mode is not None or create:
                item.tool_effects_mode = requested_mode
            if item.tool_effects_mode == "isolated" and question.scenario_id is None:
                raise EvaluationQuestionSetConflictError("Keep a stable scenario_id for an isolated question.")
            item.turns = _turn_rows(question.turns)
            item.scenario_id = question.scenario_id
            item.eval_environment = question.eval_environment
            item.tool_mocks = [mock.model_dump(mode="json") for mock in question.tool_mocks]
            existing.updated_at = _next_question_set_revision(revision)
            if create:
                try:
                    await session.flush()
                except IntegrityError as exc:
                    if constraint_name(exc) != "evaluation_question_set_items_pkey":
                        raise
                    raise EvaluationQuestionSetConflictError("The requested question ID is already in use.") from exc
            return existing

    @staticmethod
    async def delete_question_set(*, question_set_id: str) -> bool:
        """Delete a question set while preserving any run snapshots."""
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            existing = await session.scalar(
                select(EvaluationQuestionSet).where(EvaluationQuestionSet.id == question_set_id).with_for_update()
            )
            if existing is None:
                return False
            await session.delete(existing)
        return True

    @staticmethod
    async def start_candidate_attempt(*, run_id: str, ownership: BatchJobOwnership, attempt_id: str) -> bool:
        now = utc_now_naive()
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            await EvaluationRunService._require_processing_claim(session, ownership)
            run = await EvaluationRunService._locked_run(session, run_id=run_id)
            if cast(str | None, run.active_job_id) != ownership.job_id or cast(str, run.status) in {
                "cancelled",
                "failed",
                "completed",
            }:
                return False
            attempt = await EvaluationRunService._owned_candidate(session, run_id=run_id, attempt_id=attempt_id)
            attempt_status = cast(str, attempt.status)
            if attempt_status != "pending":
                if attempt_status == "running":
                    attempt.status = "unknown"
                    attempt.error = "Worker restarted after candidate execution may have reached the provider."
                    attempt.error_category = "unknown_outcome"
                    attempt.updated_at = now
                    await session.execute(
                        update(EvaluationJudgeAttempt)
                        .where(
                            EvaluationJudgeAttempt.candidate_attempt_id == attempt_id,
                            EvaluationJudgeAttempt.status == "pending",
                        )
                        .values(
                            status="not_run",
                            error="Candidate outcome is unknown; the judge was not run.",
                            error_category=None,
                            updated_at=now,
                        )
                    )
                    await EvaluationRunService._refresh_run_status(session, run)
                return False
            attempt.status = "running"
            attempt.error = None
            attempt.error_category = None
            attempt.updated_at = now
            run.status = "running"
            run.updated_at = now
            return True

    @staticmethod
    async def record_candidate_attempt(
        *, run_id: str, ownership: BatchJobOwnership, outcome: EvaluationCandidateAttemptUpdate
    ) -> None:
        now = utc_now_naive()
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            await EvaluationRunService._require_processing_claim(session, ownership)
            run = await EvaluationRunService._locked_run(session, run_id=run_id)
            if cast(str | None, run.active_job_id) != ownership.job_id:
                raise ValueError("Evaluation worker no longer owns the active run")
            attempt = await EvaluationRunService._owned_candidate(
                session,
                run_id=run_id,
                attempt_id=outcome.attempt_id,
            )
            if cast(str, attempt.status) != "running":
                raise ValueError(f"Evaluation candidate attempt '{outcome.attempt_id}' is not running")
            if outcome.status == "completed" and (outcome.conversation_id is None or not outcome.candidate_answer):
                raise ValueError("Completed candidate attempts require a conversation and candidate answer")
            if outcome.status != "completed" and outcome.candidate_answer is not None:
                raise ValueError("Non-completed candidate attempts cannot have a candidate answer")
            if (outcome.status == "completed") != (outcome.failed_turn is None):
                raise ValueError("Exactly the non-completed candidate attempts record the turn they failed at")
            attempt.status = outcome.status
            attempt.conversation_id = outcome.conversation_id
            attempt.candidate_answer = outcome.candidate_answer
            attempt.error = outcome.error
            attempt.error_category = outcome.error_category
            attempt.failed_turn = outcome.failed_turn
            attempt.updated_at = now
            if outcome.status != "completed":
                await session.execute(
                    update(EvaluationJudgeAttempt)
                    .where(
                        EvaluationJudgeAttempt.candidate_attempt_id == attempt.id,
                        EvaluationJudgeAttempt.status == "pending",
                    )
                    .values(
                        status="not_run",
                        error="Candidate did not complete; the judge was not run.",
                        error_category=None,
                        updated_at=now,
                    )
                )
            await EvaluationRunService._refresh_run_status(session, run)

    @staticmethod
    async def start_judge_attempt(
        *,
        run_id: str,
        ownership: BatchJobOwnership,
        judge_attempt_id: str,
        judge_contract: EvaluationJudgeContract | None = None,
    ) -> bool:
        now = utc_now_naive()
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            await EvaluationRunService._require_processing_claim(session, ownership)
            run = await EvaluationRunService._locked_run(session, run_id=run_id)
            if cast(str | None, run.active_job_id) != ownership.job_id or cast(str, run.status) in {
                "cancelled",
                "failed",
                "completed",
            }:
                return False
            judge = await EvaluationRunService._owned_judge(
                session,
                run_id=run_id,
                judge_attempt_id=judge_attempt_id,
            )
            candidate = await EvaluationRunService._owned_candidate(
                session,
                run_id=run_id,
                attempt_id=judge.candidate_attempt_id,
            )
            if cast(str, candidate.status) != "completed" or not cast(str | None, candidate.conversation_id):
                raise ValueError("Judge attempts require a completed candidate conversation")
            judge_status = cast(str, judge.status)
            if judge_status != "pending":
                if judge_status == "running":
                    judge.status = "unknown"
                    judge.error = "Worker restarted after judge execution may have reached the provider."
                    judge.error_category = "unknown_outcome"
                    judge.updated_at = now
                    await EvaluationRunService._refresh_run_status(session, run)
                return False
            judge.status = "running"
            judge.judge_contract = judge_contract.model_dump(mode="json") if judge_contract is not None else None
            judge.error = None
            judge.error_category = None
            judge.updated_at = now
            run.status = "running"
            run.updated_at = now
            return True

    @staticmethod
    async def record_judge_attempt(
        *, run_id: str, ownership: BatchJobOwnership, outcome: EvaluationJudgeAttemptUpdate
    ) -> None:
        if outcome.status == "completed" and (
            outcome.verdict is None or outcome.turn_verdicts is None or outcome.conversation_id is None
        ):
            raise ValueError("Completed judge attempts require a verdict, its turn verdicts, and a conversation")
        if outcome.status != "completed" and (outcome.verdict is not None or outcome.turn_verdicts is not None):
            raise ValueError("Non-completed judge attempts cannot have a verdict")
        now = utc_now_naive()
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            await EvaluationRunService._require_processing_claim(session, ownership)
            run = await EvaluationRunService._locked_run(session, run_id=run_id)
            if cast(str | None, run.active_job_id) != ownership.job_id:
                raise ValueError("Evaluation worker no longer owns the active run")
            judge = await EvaluationRunService._owned_judge(
                session,
                run_id=run_id,
                judge_attempt_id=outcome.judge_attempt_id,
            )
            if cast(str, judge.status) != "running":
                raise ValueError(f"Evaluation judge attempt '{outcome.judge_attempt_id}' is not running")
            judge.status = outcome.status
            judge.conversation_id = outcome.conversation_id
            judge.verdict = outcome.verdict
            judge.turn_verdicts = outcome.turn_verdicts
            judge.error = outcome.error
            judge.error_category = outcome.error_category
            judge.updated_at = now
            await EvaluationRunService._refresh_run_status(session, run)

    @staticmethod
    async def fail_run(
        *,
        run_id: str,
        job_id: str,
        error: str,
        ownership: BatchJobOwnership | None = None,
        failed_claim_generation: int | None = None,
    ) -> bool:
        if (ownership is None) == (failed_claim_generation is None):
            raise ValueError("Evaluation run failure requires one exact batch-job claim")
        if ownership is not None and ownership.job_id != job_id:
            raise ValueError("Evaluation run failure job ID does not match its processing claim")
        if failed_claim_generation is not None and (
            type(failed_claim_generation) is not int or failed_claim_generation < 0
        ):
            raise ValueError("Failed evaluation claim generation must be a non-negative integer")
        now = utc_now_naive()
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            if ownership is not None:
                if not await mark_failed_in_session(session, ownership, error):
                    raise BatchJobClaimLost(f"Evaluation worker no longer owns batch job {job_id!r}")
                job_was_already_failed = False
            else:
                job_was_already_failed = not await fail_queued_job_if_generation_in_session(
                    session,
                    job_id=job_id,
                    claim_generation=failed_claim_generation,
                    error=error,
                )
                if job_was_already_failed and not await EvaluationRunService._owns_failed_generation(
                    session, job_id=job_id, claim_generation=failed_claim_generation
                ):
                    return False
            run = await EvaluationRunService._locked_run(session, run_id=run_id)
            run_status = cast(str, run.status)
            active_job_id = cast(str | None, run.active_job_id)
            if active_job_id != job_id or run_status not in {"queued", "running"}:
                if job_was_already_failed and run_status == "failed" and active_job_id is None:
                    return True
                if job_was_already_failed:
                    return False
                raise ValueError("Evaluation run no longer matches the job being failed")
            await EvaluationRunService._transition_run_attempts(
                session,
                run_id=run_id,
                from_status="running",
                to_status="unknown",
                candidate_error="Worker stopped after candidate execution may have reached the provider.",
                judge_error="Worker stopped after judge execution may have reached the provider.",
                now=now,
            )
            await EvaluationRunService._transition_run_attempts(
                session,
                run_id=run_id,
                from_status="pending",
                to_status="not_run",
                candidate_error=error,
                judge_error=error,
                now=now,
            )
            run.status = "failed"
            run.active_job_id = None
            run.updated_at = now
            return True

    @staticmethod
    async def cancel_run(*, run_id: str) -> list[str]:
        """Stop a queued or running run; return the conversations of its attempts still in flight.

        Every attempt not yet started becomes ``not_run`` and the run is ``cancelled`` at once. A job a worker
        has claimed stays with that worker, which records its in-flight attempts after their chats are
        cancelled and then closes the job (``close_cancelled_run``). An unclaimed job is closed here; any
        attempt an earlier worker left ``running`` may have reached its provider and becomes ``unknown``.
        Cancelling a cancelled run changes nothing and returns its in-flight conversations again, so a retry
        re-delivers their cancellation. A completed or failed run cannot be cancelled.
        """
        now = utc_now_naive()
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            job_id = await session.scalar(select(EvaluationRun.active_job_id).where(EvaluationRun.id == run_id))
            # Lock the job before the run: the order every worker transition takes.
            job_status = (
                await session.scalar(
                    text("SELECT status FROM batch_jobs WHERE id = :job_id FOR UPDATE"), {"job_id": job_id}
                )
                if job_id is not None
                else None
            )
            run = await EvaluationRunService._locked_run(session, run_id=run_id)
            if cast(str | None, run.active_job_id) != job_id:
                raise ValueError(f"Evaluation run '{run_id}' changed while it was being cancelled; retry")
            run_status = cast(str, run.status)
            if run_status in {"completed", "failed"}:
                raise ValueError(f"Evaluation run '{run_id}' is already {run_status} and cannot be cancelled")
            question_ids = select(EvaluationQuestion.id).where(EvaluationQuestion.run_id == run_id)
            in_flight = union(
                select(EvaluationCandidateAttempt.conversation_id).where(
                    EvaluationCandidateAttempt.question_id.in_(question_ids),
                    EvaluationCandidateAttempt.status == "running",
                    EvaluationCandidateAttempt.conversation_id.is_not(None),
                ),
                select(EvaluationJudgeAttempt.conversation_id)
                .join(
                    EvaluationCandidateAttempt,
                    EvaluationCandidateAttempt.id == EvaluationJudgeAttempt.candidate_attempt_id,
                )
                .where(
                    EvaluationCandidateAttempt.question_id.in_(question_ids),
                    EvaluationJudgeAttempt.status == "running",
                    EvaluationJudgeAttempt.conversation_id.is_not(None),
                ),
            )
            conversation_ids = sorted((await session.scalars(in_flight)).all())
            if run_status == "cancelled":
                return conversation_ids
            if job_status not in {"queued", "processing"}:
                raise ValueError(f"Evaluation run '{run_id}' no longer matches its job")
            await EvaluationRunService._transition_run_attempts(
                session,
                run_id=run_id,
                from_status="pending",
                to_status="not_run",
                candidate_error="Run cancelled before candidate execution.",
                judge_error="Run cancelled before judge execution.",
                now=now,
            )
            if job_status == "queued":
                await EvaluationRunService._close_cancelled_job(session, run=run, job_id=job_id, now=now)
            run.status = "cancelled"
            run.updated_at = now
            return conversation_ids

    @staticmethod
    async def close_cancelled_run(*, run_id: str, ownership: BatchJobOwnership) -> bool:
        """Close the worker's job when its run was cancelled; return whether it was.

        The worker calls this once it has stopped claiming work and none of its own attempts is in flight, so an
        attempt still ``running`` was left by an earlier worker whose provider call may have been sent.
        """
        now = utc_now_naive()
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            await EvaluationRunService._require_processing_claim(session, ownership)
            run = await EvaluationRunService._locked_run(session, run_id=run_id)
            # A run that completed has already released its job.
            if cast(str, run.status) != "cancelled" or cast(str | None, run.active_job_id) != ownership.job_id:
                return False
            await EvaluationRunService._close_cancelled_job(session, run=run, job_id=ownership.job_id, now=now)
            run.updated_at = now
            return True

    @staticmethod
    async def _close_cancelled_job(session: Any, *, run: EvaluationRun, job_id: str, now: datetime) -> None:
        await EvaluationRunService._transition_run_attempts(
            session,
            run_id=cast(str, run.id),
            from_status="running",
            to_status="unknown",
            candidate_error="Run cancelled during candidate execution.",
            judge_error="Run cancelled during judge execution.",
            now=now,
        )
        if not await mark_cancelled_in_session(session, job_id, "Evaluation run cancelled"):
            raise ValueError(f"Evaluation job '{job_id}' could not be cancelled")
        run.active_job_id = None

    @staticmethod
    async def rerun_candidate_attempt(
        *,
        run_id: str,
        source_attempt_id: str,
        execution_principal: AuthenticatedPrincipal,
        idempotency_key: str,
    ) -> str:
        job_key = f"evaluation:candidate-rerun:{run_id}:{source_attempt_id}:{idempotency_key}"
        fingerprint = EvaluationRunService._fingerprint({"run_id": run_id, "source_attempt_id": source_attempt_id})
        existing_id = await EvaluationRunService._existing_work_item_id(
            caller=execution_principal,
            idempotency_key=job_key,
            request_fingerprint=fingerprint,
            item_key="candidate_attempt_id",
        )
        if existing_id is not None:
            return existing_id

        now = utc_now_naive()
        new_attempt_id = EvaluationRunService._new_id("attempt")
        job_id = EvaluationRunService._new_id("evaljob")
        database = await get_database()
        try:
            async with database.async_session_factory() as session, session.begin():
                run = await EvaluationRunService._locked_run(session, run_id=run_id)
                EvaluationRunService._require_rerunnable(run)
                source = await EvaluationRunService._owned_candidate(
                    session,
                    run_id=run_id,
                    attempt_id=source_attempt_id,
                )
                if cast(str, source.status) in {"pending", "running"}:
                    raise ValueError("A candidate can only be rerun after its current attempt is terminal")
                judge_template = await session.scalar(
                    select(EvaluationJudgeAttempt)
                    .where(EvaluationJudgeAttempt.candidate_attempt_id == source.id)
                    .order_by(EvaluationJudgeAttempt.attempt_number.desc())
                    .limit(1)
                )
                if judge_template is None:
                    raise ValueError("Evaluation candidate has no judge configuration")
                if cast(str, judge_template.status) in {"pending", "running"}:
                    raise ValueError("A candidate can only be rerun after its judge attempt is terminal")
                next_number = await session.scalar(
                    select(func.max(EvaluationCandidateAttempt.attempt_number)).where(
                        EvaluationCandidateAttempt.question_id == source.question_id,
                        EvaluationCandidateAttempt.candidate_position == source.candidate_position,
                    )
                )
                attempt = EvaluationCandidateAttempt(
                    id=new_attempt_id,
                    question_id=source.question_id,
                    agent_id=source.agent_id,
                    model_id=source.model_id,
                    reasoning=source.reasoning,
                    request_overrides=source.request_overrides,
                    label=source.label,
                    candidate_position=source.candidate_position,
                    attempt_number=int(next_number or 0) + 1,
                    status="pending",
                    created_at=now,
                    updated_at=now,
                )
                session.add(attempt)
                await session.flush()
                session.add(
                    EvaluationJudgeAttempt(
                        id=EvaluationRunService._new_id("judge"),
                        candidate_attempt_id=attempt.id,
                        judge_agent_id=judge_template.judge_agent_id,
                        model_id=run.judge_model_id,
                        reasoning=run.judge_reasoning,
                        attempt_number=1,
                        status="pending",
                        created_at=now,
                        updated_at=now,
                    )
                )
                run.status = "queued"
                run.active_job_id = job_id
                run.updated_at = now
                await EvaluationRunService._enqueue_work(
                    session,
                    job_id=job_id,
                    run_id=run_id,
                    execution_principal=execution_principal,
                    work_items=[{"candidate_attempt_id": attempt.id}],
                    idempotency_key=job_key,
                    request_fingerprint=fingerprint,
                )
        except (ValueError, IntegrityError):
            existing_id = await EvaluationRunService._existing_work_item_id(
                caller=execution_principal,
                idempotency_key=job_key,
                request_fingerprint=fingerprint,
                item_key="candidate_attempt_id",
            )
            if existing_id is not None:
                return existing_id
            raise
        return new_attempt_id

    @staticmethod
    async def rerun_question(
        *,
        run_id: str,
        question_id: str,
        execution_principal: AuthenticatedPrincipal,
        idempotency_key: str,
    ) -> None:
        job_key = f"evaluation:question-rerun:{run_id}:{question_id}:{idempotency_key}"
        fingerprint = EvaluationRunService._fingerprint({"run_id": run_id, "question_id": question_id})
        existing = await EvaluationRunService._existing_job_config(
            caller=execution_principal,
            idempotency_key=job_key,
            request_fingerprint=fingerprint,
        )
        if existing is not None:
            return

        now = utc_now_naive()
        job_id = EvaluationRunService._new_id("evaljob")
        database = await get_database()
        try:
            async with database.async_session_factory() as session, session.begin():
                run = await EvaluationRunService._locked_run(session, run_id=run_id)
                EvaluationRunService._require_rerunnable(run)
                question = await session.scalar(
                    select(EvaluationQuestion)
                    .where(EvaluationQuestion.id == question_id, EvaluationQuestion.run_id == run_id)
                    .with_for_update()
                )
                if question is None:
                    raise ValueError(f"Evaluation question '{question_id}' was not found in run '{run_id}'")

                sources = list(
                    await session.scalars(
                        select(EvaluationCandidateAttempt)
                        .options(selectinload(EvaluationCandidateAttempt.judge_attempts))
                        .where(
                            EvaluationCandidateAttempt.question_id == question_id,
                            EvaluationCandidateAttempt.attempt_number == 1,
                        )
                        .order_by(EvaluationCandidateAttempt.candidate_position)
                    )
                )
                if not sources:
                    raise ValueError("Evaluation question has no original candidate attempts to rerun")
                if any(
                    cast(str, source.status) in {"pending", "running"}
                    or any(cast(str, judge.status) in {"pending", "running"} for judge in source.judge_attempts)
                    for source in sources
                ):
                    raise ValueError("A question can only be rerun after its original candidate attempts are terminal")
                if any(not source.judge_attempts for source in sources):
                    raise ValueError("Evaluation candidate has no judge configuration")

                max_attempt_numbers = dict(
                    (
                        await session.execute(
                            select(
                                EvaluationCandidateAttempt.candidate_position,
                                func.max(EvaluationCandidateAttempt.attempt_number),
                            )
                            .where(EvaluationCandidateAttempt.question_id == question_id)
                            .group_by(EvaluationCandidateAttempt.candidate_position)
                        )
                    ).all()
                )

                work_items: list[dict[str, str]] = []
                for source in sources:
                    if source.model_id is None:
                        raise ValueError("Evaluation candidate has no model configuration")
                    judge_template = max(source.judge_attempts, key=lambda item: item.attempt_number)
                    attempt = EvaluationCandidateAttempt(
                        id=EvaluationRunService._new_id("attempt"),
                        question_id=question_id,
                        agent_id=source.agent_id,
                        model_id=source.model_id,
                        reasoning=source.reasoning,
                        request_overrides=source.request_overrides,
                        label=source.label,
                        candidate_position=source.candidate_position,
                        attempt_number=int(max_attempt_numbers[source.candidate_position]) + 1,
                        status="pending",
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(attempt)
                    session.add(
                        EvaluationJudgeAttempt(
                            id=EvaluationRunService._new_id("judge"),
                            candidate_attempt_id=attempt.id,
                            judge_agent_id=judge_template.judge_agent_id,
                            model_id=run.judge_model_id,
                            reasoning=run.judge_reasoning,
                            attempt_number=1,
                            status="pending",
                            created_at=now,
                            updated_at=now,
                        )
                    )
                    work_items.append({"candidate_attempt_id": attempt.id})

                run.status = "queued"
                run.active_job_id = job_id
                run.updated_at = now
                await EvaluationRunService._enqueue_work(
                    session,
                    job_id=job_id,
                    run_id=run_id,
                    execution_principal=execution_principal,
                    work_items=work_items,
                    idempotency_key=job_key,
                    request_fingerprint=fingerprint,
                )
        except (ValueError, IntegrityError):
            existing = await EvaluationRunService._existing_job_config(
                caller=execution_principal,
                idempotency_key=job_key,
                request_fingerprint=fingerprint,
            )
            if existing is not None:
                return
            raise

    @staticmethod
    async def rerun_judge_attempt(
        *,
        run_id: str,
        source_judge_attempt_id: str,
        execution_principal: AuthenticatedPrincipal,
        idempotency_key: str,
    ) -> str:
        job_key = f"evaluation:judge-rerun:{run_id}:{source_judge_attempt_id}:{idempotency_key}"
        fingerprint = EvaluationRunService._fingerprint(
            {"run_id": run_id, "source_judge_attempt_id": source_judge_attempt_id}
        )
        existing_id = await EvaluationRunService._existing_work_item_id(
            caller=execution_principal,
            idempotency_key=job_key,
            request_fingerprint=fingerprint,
            item_key="judge_attempt_id",
        )
        if existing_id is not None:
            return existing_id

        now = utc_now_naive()
        new_judge_id = EvaluationRunService._new_id("judge")
        job_id = EvaluationRunService._new_id("evaljob")
        database = await get_database()
        try:
            async with database.async_session_factory() as session, session.begin():
                run = await EvaluationRunService._locked_run(session, run_id=run_id)
                EvaluationRunService._require_rerunnable(run)
                source = await EvaluationRunService._owned_judge(
                    session,
                    run_id=run_id,
                    judge_attempt_id=source_judge_attempt_id,
                )
                if cast(str, source.status) in {"pending", "running"}:
                    raise ValueError("A judge can only be rerun after its current attempt is terminal")
                candidate = await EvaluationRunService._owned_candidate(
                    session,
                    run_id=run_id,
                    attempt_id=source.candidate_attempt_id,
                )
                if cast(str, candidate.status) != "completed" or not cast(str | None, candidate.conversation_id):
                    raise ValueError("Judge reruns require a completed candidate conversation")
                # Numbered across every judge of the candidate, whatever its model, so the newest sorts last.
                next_number = await session.scalar(
                    select(func.max(EvaluationJudgeAttempt.attempt_number)).where(
                        EvaluationJudgeAttempt.candidate_attempt_id == candidate.id
                    )
                )
                judge = EvaluationJudgeAttempt(
                    id=new_judge_id,
                    candidate_attempt_id=candidate.id,
                    judge_agent_id=source.judge_agent_id,
                    model_id=run.judge_model_id,
                    reasoning=run.judge_reasoning,
                    attempt_number=int(next_number) + 1,
                    status="pending",
                    created_at=now,
                    updated_at=now,
                )
                session.add(judge)
                run.status = "queued"
                run.active_job_id = job_id
                run.updated_at = now
                await EvaluationRunService._enqueue_work(
                    session,
                    job_id=job_id,
                    run_id=run_id,
                    execution_principal=execution_principal,
                    work_items=[{"judge_attempt_id": judge.id}],
                    idempotency_key=job_key,
                    request_fingerprint=fingerprint,
                )
        except (ValueError, IntegrityError):
            existing_id = await EvaluationRunService._existing_work_item_id(
                caller=execution_principal,
                idempotency_key=job_key,
                request_fingerprint=fingerprint,
                item_key="judge_attempt_id",
            )
            if existing_id is not None:
                return existing_id
            raise
        return new_judge_id

    @staticmethod
    async def _run_questions(session: Any, *, run_id: str) -> list[EvaluationQuestion]:
        return list(
            await session.scalars(
                select(EvaluationQuestion)
                .where(EvaluationQuestion.run_id == run_id)
                .order_by(EvaluationQuestion.position)
                .options(
                    selectinload(EvaluationQuestion.candidate_attempts).selectinload(
                        EvaluationCandidateAttempt.judge_attempts
                    )
                )
            )
        )

    @staticmethod
    def _latest_judge(attempt: EvaluationCandidateAttempt) -> EvaluationJudgeAttempt:
        judge = max(attempt.judge_attempts, key=lambda item: item.attempt_number, default=None)
        if judge is None:
            raise ValueError("Evaluation candidate has no judge configuration")
        return judge

    @staticmethod
    async def _enqueue_bulk(
        *,
        run_id: str,
        kind: EvaluationBulkKind,
        request: dict[str, Any],
        execution_principal: AuthenticatedPrincipal,
        idempotency_key: str,
        select_targets: Callable[[list[EvaluationQuestion]], list[EvaluationCandidateAttempt]],
        admit: Callable[[list[EvaluationCandidateAttempt]], Awaitable[None]],
        plan: Callable[[EvaluationRun, list[EvaluationCandidateAttempt], datetime], list[EvaluationJudgeAttempt]],
    ) -> list[str]:
        """Queue one job holding a work item for every target of the run; return the new attempt IDs.

        ``admit`` sees the targets before anything is queued and raises to refuse them. The targets are selected
        again under the run lock, where ``plan`` builds the new attempts. A replay of the same Idempotency-Key and
        request returns the IDs the first request queued.
        """
        job_key = f"evaluation:{kind}:{run_id}:{idempotency_key}"
        fingerprint = EvaluationRunService._fingerprint({"run_id": run_id, "kind": kind, **request})
        existing = await EvaluationRunService._existing_job_config(
            caller=execution_principal, idempotency_key=job_key, request_fingerprint=fingerprint
        )
        if existing is not None:
            return existing["result_ids"]

        database = await get_database()
        async with database.async_session_factory() as session:
            targets = select_targets(await EvaluationRunService._run_questions(session, run_id=run_id))
        if not targets:
            raise ValueError(f"Evaluation run '{run_id}' has no {_BULK_TARGETS[kind]}")
        await admit(targets)

        now = utc_now_naive()
        job_id = EvaluationRunService._new_id("evaljob")
        try:
            async with database.async_session_factory() as session, session.begin():
                run = await EvaluationRunService._locked_run(session, run_id=run_id)
                EvaluationRunService._require_rerunnable(run)
                targets = select_targets(await EvaluationRunService._run_questions(session, run_id=run_id))
                if not targets:
                    raise ValueError(f"Evaluation run '{run_id}' has no {_BULK_TARGETS[kind]}")
                new_judges = plan(run, targets, now)
                session.add_all(new_judges)
                run.status = "queued"
                run.active_job_id = job_id
                run.updated_at = now
                await session.flush()
                work_items = (
                    [{"candidate_attempt_id": cast(str, judge.candidate_attempt.id)} for judge in new_judges]
                    if kind == "rerun_failed"
                    else [{"judge_attempt_id": cast(str, judge.id)} for judge in new_judges]
                )
                await EvaluationRunService._enqueue_work(
                    session,
                    job_id=job_id,
                    run_id=run_id,
                    execution_principal=execution_principal,
                    work_items=work_items,
                    idempotency_key=job_key,
                    request_fingerprint=fingerprint,
                    bulk_kind=kind,
                )
        except (ValueError, IntegrityError):
            existing = await EvaluationRunService._existing_job_config(
                caller=execution_principal, idempotency_key=job_key, request_fingerprint=fingerprint
            )
            if existing is not None:
                return existing["result_ids"]
            raise
        return [next(iter(item.values())) for item in work_items]

    @staticmethod
    async def rerun_failed(
        *,
        run_id: str,
        include_unknown: bool,
        admit: Callable[[list[EvaluationCandidateAttempt]], Awaitable[None]],
        execution_principal: AuthenticatedPrincipal,
        idempotency_key: str,
    ) -> list[str]:
        """Queue a new attempt and judge for every current execution failure or answer judged wrong.

        ``include_unknown`` also reruns slots whose latest attempt is ``unknown``. Returns the new attempt IDs.
        """

        def plan(
            run: EvaluationRun, sources: list[EvaluationCandidateAttempt], now: datetime
        ) -> list[EvaluationJudgeAttempt]:
            return [
                EvaluationJudgeAttempt(
                    id=EvaluationRunService._new_id("judge"),
                    candidate_attempt=EvaluationCandidateAttempt(
                        id=EvaluationRunService._new_id("attempt"),
                        question_id=source.question_id,
                        agent_id=source.agent_id,
                        model_id=source.model_id,
                        reasoning=source.reasoning,
                        request_overrides=source.request_overrides,
                        label=source.label,
                        candidate_position=source.candidate_position,
                        attempt_number=source.attempt_number + 1,
                        status="pending",
                        created_at=now,
                        updated_at=now,
                    ),
                    judge_agent_id=EvaluationRunService._latest_judge(source).judge_agent_id,
                    model_id=run.judge_model_id,
                    reasoning=run.judge_reasoning,
                    attempt_number=1,
                    status="pending",
                    created_at=now,
                    updated_at=now,
                )
                for source in sources
            ]

        return await EvaluationRunService._enqueue_bulk(
            run_id=run_id,
            kind="rerun_failed",
            request={"include_unknown": include_unknown},
            execution_principal=execution_principal,
            idempotency_key=idempotency_key,
            select_targets=lambda questions: failed_candidate_attempts(questions, include_unknown=include_unknown),
            admit=admit,
            plan=plan,
        )

    @staticmethod
    async def rejudge(
        *,
        run_id: str,
        judge: EvaluationModelConfig,
        only_verdict: EvaluationVerdict | None,
        admit: Callable[[list[EvaluationCandidateAttempt]], Awaitable[None]],
        execution_principal: AuthenticatedPrincipal,
        idempotency_key: str,
    ) -> list[str]:
        """Queue a new judge attempt for every completed latest slot attempt, or those with ``only_verdict``.

        ``judge`` judges these attempts only; the run's own judge is unchanged. Each new judge attempt records the
        model and reasoning it dispatches with. Returns the new judge attempt IDs.
        """

        def plan(
            _run: EvaluationRun, attempts: list[EvaluationCandidateAttempt], now: datetime
        ) -> list[EvaluationJudgeAttempt]:
            return [
                EvaluationJudgeAttempt(
                    id=EvaluationRunService._new_id("judge"),
                    candidate_attempt_id=attempt.id,
                    judge_agent_id=EvaluationRunService._latest_judge(attempt).judge_agent_id,
                    model_id=judge.model_id,
                    reasoning=judge.reasoning.model_dump(mode="json"),
                    # Numbered across every judge of the candidate, whatever its model, so the newest sorts last.
                    attempt_number=EvaluationRunService._latest_judge(attempt).attempt_number + 1,
                    status="pending",
                    created_at=now,
                    updated_at=now,
                )
                for attempt in attempts
            ]

        return await EvaluationRunService._enqueue_bulk(
            run_id=run_id,
            kind="rejudge",
            request={
                "judge": {"model_id": judge.model_id, "reasoning": judge.reasoning.model_dump(mode="json")},
                "only_verdict": only_verdict,
            },
            execution_principal=execution_principal,
            idempotency_key=idempotency_key,
            select_targets=lambda questions: rejudge_candidate_attempts(questions, only_verdict=only_verdict),
            admit=admit,
            plan=plan,
        )

    @staticmethod
    async def projected_bulk_cost(run: EvaluationRun, *, kind: EvaluationBulkKind, count: int) -> Decimal | None:
        """Project what ``count`` bulk work items cost from this run's own exact settled costs so far.

        A rerun-failed item is priced as the mean of a completed candidate attempt plus its first completed judge; a
        re-judge item as the mean completed judge attempt. ``None`` when no such item has an exact cost yet. This is
        a projection that decides whether to queue the items, never spend: each provider call is still admitted.
        """
        metrics = await EvaluationRunService.get_attempt_metrics(cast(str, run.id))

        def exact(attempt_id: str) -> Decimal | None:
            cost = metrics[attempt_id].cost
            return Decimal(str(cost.value)) if cost.status == "available" and cost.value is not None else None

        samples: list[Decimal] = []
        for question in run.questions:
            for attempt in question.candidate_attempts:
                judged = [
                    cost
                    for judge in attempt.judge_attempts
                    if cast(str, judge.status) == "completed" and (cost := exact(cast(str, judge.id))) is not None
                ]
                if kind == "rejudge":
                    samples.extend(judged)
                elif (
                    cast(str, attempt.status) == "completed"
                    and judged
                    and (cost := exact(cast(str, attempt.id))) is not None
                ):
                    samples.append(cost + judged[0])
        if not samples:
            return None
        return sum(samples, Decimal(0)) / len(samples) * count

    @staticmethod
    async def get_bulk_activity(run: EvaluationRun) -> EvaluationBulkActivity | None:
        """The progress of the bulk job the run is processing; ``None`` when its active job, if any, is not bulk."""
        if run.active_job_id is None:
            return None
        database = await get_database()
        async with database.async_session_factory() as session:
            job = (
                await session.execute(
                    text(
                        "SELECT total_items, processed_items, metadata->'config'->>'bulk_kind' AS bulk_kind "
                        "FROM batch_jobs WHERE id = :job_id"
                    ),
                    {"job_id": run.active_job_id},
                )
            ).one()
        if job.bulk_kind is None:
            return None
        return EvaluationBulkActivity(kind=job.bulk_kind, enqueued=job.total_items, done=job.processed_items)

    @staticmethod
    async def get_run(*, run_id: str) -> EvaluationRun | None:
        database = await get_database()
        async with database.async_session_factory() as session:
            return await session.scalar(
                select(EvaluationRun)
                .where(EvaluationRun.id == run_id)
                .options(
                    selectinload(EvaluationRun.questions)
                    .selectinload(EvaluationQuestion.candidate_attempts)
                    .selectinload(EvaluationCandidateAttempt.judge_attempts)
                )
            )

    @staticmethod
    async def run_cancelled(*, run_id: str) -> bool:
        """Whether the run was cancelled, so its worker must stop claiming work."""
        database = await get_database()
        async with database.async_session_factory() as session:
            status = await session.scalar(select(EvaluationRun.status).where(EvaluationRun.id == run_id))
        return status == "cancelled"

    @staticmethod
    async def get_run_budget(*, run_id: str) -> RunBudget | None:
        """The cap every provider call of this run is admitted against, if the run has one."""
        database = await get_database()
        async with database.async_session_factory() as session:
            row = (await session.execute(select(EvaluationRun.max_cost_usd).where(EvaluationRun.id == run_id))).one()
        return RunBudget(run_id=run_id, cap_usd=row.max_cost_usd) if row.max_cost_usd is not None else None

    @staticmethod
    async def list_lab_evaluations(*, session_id: str) -> list[EvaluationLabRunReference]:
        """Latest run per scope, draft group and validation question-set selection."""
        context = EvaluationRun.source_evaluation
        scope = context["scope"].astext
        candidate_ids = context["candidate_ids"]
        validation_ids = context["validation_question_set_ids"]
        async with (await get_database()).async_session_factory() as session:
            rows = (
                await session.execute(
                    select(EvaluationRun.id, context, EvaluationRun.created_at)
                    .where(context["session_id"].astext == session_id)
                    .distinct(scope, candidate_ids, validation_ids)
                    .order_by(
                        scope, candidate_ids, validation_ids, EvaluationRun.created_at.desc(), EvaluationRun.id.desc()
                    )
                )
            ).all()
        return [
            EvaluationLabRunReference(
                run_id=row.id,
                scope=row.source_evaluation["scope"],
                candidate_ids=row.source_evaluation["candidate_ids"],
                validation_question_set_ids=row.source_evaluation.get("validation_question_set_ids"),
                source_config_fingerprint=row.source_evaluation.get("source_config_fingerprint"),
            )
            for row in sorted(rows, key=lambda row: (row.created_at, row.id))
        ]

    @staticmethod
    async def get_agent_configuration(*, run_id: str) -> dict[str, Any] | None:
        """Read a server-owned configuration snapshot without exposing its definition to clients."""
        async with (await get_database()).async_session_factory() as session:
            return await session.scalar(select(EvaluationRun.agent_configuration).where(EvaluationRun.id == run_id))

    @staticmethod
    async def get_dispatch_configuration(*, run_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Read both execution guards in one round trip, without loading the attempt matrix."""
        async with (await get_database()).async_session_factory() as session:
            row = (
                await session.execute(
                    select(
                        EvaluationRun.source_evaluation,
                        EvaluationRun.agent_configuration,
                    ).where(EvaluationRun.id == run_id)
                )
            ).one()
            return row.source_evaluation, row.agent_configuration

    @staticmethod
    async def get_judge_request_overrides(*, run_id: str) -> dict[str, Any] | None:
        """Load the frozen judge settings once per claimed work batch."""
        async with (await get_database()).async_session_factory() as session:
            result = await session.execute(
                select(EvaluationRun.judge_request_overrides).where(EvaluationRun.id == run_id)
            )
            return result.scalar_one()

    @staticmethod
    async def get_work_item_contexts(
        *,
        run_id: str,
        candidate_attempt_ids: Sequence[str],
        judge_attempt_ids: Sequence[str],
    ) -> tuple[
        dict[str, tuple[Any, Any, list[Any]]],
        dict[str, tuple[Any, Any, Any]],
    ]:
        """Load only the question/attempt rows needed for one bounded worker page."""
        conditions = []
        if candidate_attempt_ids:
            conditions.append(EvaluationCandidateAttempt.id.in_(candidate_attempt_ids))
        if judge_attempt_ids:
            conditions.append(EvaluationJudgeAttempt.id.in_(judge_attempt_ids))
        if not conditions:
            return {}, {}

        database = await get_database()
        async with database.async_session_factory() as session:
            result = await session.execute(
                select(EvaluationQuestion, EvaluationCandidateAttempt, EvaluationJudgeAttempt)
                .join(EvaluationCandidateAttempt, EvaluationCandidateAttempt.question_id == EvaluationQuestion.id)
                .join(EvaluationRun, EvaluationRun.id == EvaluationQuestion.run_id)
                .outerjoin(
                    EvaluationJudgeAttempt,
                    EvaluationJudgeAttempt.candidate_attempt_id == EvaluationCandidateAttempt.id,
                )
                .where(EvaluationRun.id == run_id, or_(*conditions))
                .order_by(
                    EvaluationQuestion.position,
                    EvaluationCandidateAttempt.candidate_position,
                    EvaluationCandidateAttempt.attempt_number,
                    EvaluationJudgeAttempt.attempt_number,
                    EvaluationJudgeAttempt.id,
                )
            )
            candidate_contexts: dict[str, tuple[Any, Any, list[Any]]] = {}
            judge_contexts: dict[str, tuple[Any, Any, Any]] = {}
            for question, attempt, judge in result:
                if attempt.id in candidate_attempt_ids:
                    context = candidate_contexts.setdefault(attempt.id, (question, attempt, []))
                    if judge is not None:
                        context[2].append(judge)
                if judge is not None and judge.id in judge_attempt_ids:
                    judge_contexts[judge.id] = (question, attempt, judge)

            return candidate_contexts, judge_contexts

    @staticmethod
    async def record_attempt_conversation_id(
        *,
        run_id: str,
        ownership: BatchJobOwnership,
        attempt_id: str,
        attempt_type: Literal["candidate", "judge"],
        conversation_id: str,
    ) -> bool:
        """Persist chat identity as soon as execution creates a conversation.

        Returns ``False`` when the run has been cancelled, so the caller stops the chat it just started.
        """
        if not conversation_id:
            raise ValueError("Evaluation conversation ID is required")
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            await EvaluationRunService._require_processing_claim(session, ownership)
            run: Any = await EvaluationRunService._locked_run(session, run_id=run_id)
            if run.active_job_id != ownership.job_id:
                raise ValueError("Evaluation worker no longer owns the active run")
            attempt: Any
            if attempt_type == "candidate":
                attempt = await EvaluationRunService._owned_candidate(session, run_id=run_id, attempt_id=attempt_id)
            else:
                attempt = await EvaluationRunService._owned_judge(session, run_id=run_id, judge_attempt_id=attempt_id)
            if attempt.status != "running":
                raise ValueError(f"Evaluation {attempt_type} attempt '{attempt_id}' is not running")
            attempt.conversation_id = conversation_id
            attempt.updated_at = utc_now_naive()
            return cast(str, run.status) != "cancelled"

    @staticmethod
    async def get_reports(runs: Sequence[EvaluationRun]) -> dict[str, EvaluationRunReport]:
        """Build reports for loaded runs with one measurement query for the whole page."""
        if not runs:
            return {}
        database = await get_database()
        async with database.async_session_factory() as session:
            rows = await session.execute(_attempt_measures_select([cast(str, run.id) for run in runs]))
        measures = {row.attempt_id: _attempt_measures(row) for row in rows}
        return {cast(str, run.id): build_evaluation_run_report(run, measures) for run in runs}

    @staticmethod
    async def get_attempt_metrics(run_id: str) -> dict[str, EvaluationAttemptMetrics]:
        """Metrics for every candidate and judge attempt of one run, keyed by attempt id, in one query."""
        database = await get_database()
        async with database.async_session_factory() as session:
            rows = await session.execute(_attempt_metrics_select(run_id))
        return {row.attempt_id: _attempt_metrics(row) for row in rows}

    @staticmethod
    async def _run_list_totals(
        run_ids: Sequence[str],
    ) -> dict[str, tuple[EvaluationReportMetric, EvaluationReportMetric]]:
        """Aggregate run-table totals in SQL, grouped by measurement gap, without loading every attempt row."""
        if not run_ids:
            return {}
        measures = _attempt_measures_select(run_ids).cte("evaluation_attempt_measures")
        groups = select(
            measures.c.run_id,
            measures.c.spend_gap,
            measures.c.duration_gap,
            func.sum(measures.c.settled_usd).label("settled_usd"),
            func.sum(measures.c.execution_duration_ms).label("execution_duration_ms"),
            func.count(measures.c.conversation_id).label("executions"),
            func.count().label("attempts"),
        ).group_by(measures.c.run_id, measures.c.spend_gap, measures.c.duration_gap)
        database = await get_database()
        async with database.async_session_factory() as session:
            rows = list(await session.execute(groups))

        spend: dict[str, list[_Contribution]] = {run_id: [] for run_id in run_ids}
        execution_time: dict[str, list[_Contribution]] = {run_id: [] for run_id in run_ids}
        for row in rows:
            spend[row.run_id].append(
                _Contribution(row.spend_gap, Decimal(row.settled_usd), row.executions, row.attempts)
            )
            execution_time[row.run_id].append(
                _Contribution(row.duration_gap, Decimal(row.execution_duration_ms) / 1000, row.executions, row.attempts)
            )
        return {
            run_id: (
                _coverage_metric(spend[run_id], unit="usd_total", provenance="usage_ledger"),
                _coverage_metric(execution_time[run_id], unit="seconds_total", provenance="execution_metrics"),
            )
            for run_id in run_ids
        }

    @staticmethod
    async def list_runs(
        *, limit: int, offset: int = 0, after: tuple[datetime, str] | None = None, include_total: bool = True
    ) -> tuple[list[EvaluationRunListItem], int]:
        database = await get_database()
        async with database.async_session_factory() as session:
            public_runs = text("(evaluation_runs.agent_configuration ->> 'skill_preview') IS NULL")
            total = (
                int(await session.scalar(select(func.count()).select_from(EvaluationRun).where(public_runs)) or 0)
                if include_total
                else 0
            )
            page_filter = public_runs
            if after is not None:
                page_filter = and_(
                    public_runs,
                    tuple_(EvaluationRun.created_at, EvaluationRun.id) < tuple_(after[0], after[1]),
                )
            run_page = (
                select(
                    EvaluationRun.id,
                    EvaluationRun.name,
                    EvaluationRun.owner_user_id,
                    EvaluationRun.status,
                    EvaluationRun.created_at,
                    EvaluationRun.updated_at,
                    EvaluationRun.question_set_ids,
                    EvaluationRun.max_cost_usd,
                    EvaluationRun.judge_model_id,
                    EvaluationRun.judge_reasoning,
                    EvaluationRun.source_evaluation,
                )
                .where(page_filter)
                .order_by(EvaluationRun.created_at.desc(), EvaluationRun.id.desc())
                .limit(limit)
                .offset(offset)
                .cte("evaluation_run_page")
            )
            question_summary = (
                select(
                    EvaluationQuestion.run_id,
                    func.count(EvaluationQuestion.id).label("question_count"),
                    func.max(
                        case(
                            (EvaluationQuestion.position == 0, EvaluationQuestion.turns[0]["question"].astext),
                            else_=None,
                        )
                    ).label("first_question"),
                )
                .join(run_page, run_page.c.id == EvaluationQuestion.run_id)
                .group_by(EvaluationQuestion.run_id)
                .subquery()
            )
            current_attempts = (
                select(
                    EvaluationQuestion.run_id,
                    EvaluationCandidateAttempt.status,
                    EvaluationCandidateAttempt.agent_id,
                    EvaluationCandidateAttempt.model_id,
                    func.row_number()
                    .over(
                        partition_by=(EvaluationQuestion.id, EvaluationCandidateAttempt.candidate_position),
                        order_by=EvaluationCandidateAttempt.attempt_number.desc(),
                    )
                    .label("slot_rank"),
                )
                .join(EvaluationCandidateAttempt, EvaluationCandidateAttempt.question_id == EvaluationQuestion.id)
                .join(run_page, run_page.c.id == EvaluationQuestion.run_id)
                .subquery()
            )
            attempt_summary = (
                select(
                    current_attempts.c.run_id,
                    func.count().label("candidate_attempt_count"),
                    func.array_agg(func.distinct(current_attempts.c.agent_id)).label("agent_ids"),
                    func.array_agg(func.distinct(current_attempts.c.model_id)).label("model_ids"),
                    func.count()
                    .filter(current_attempts.c.status == "completed")
                    .label("completed_candidate_attempt_count"),
                )
                .where(current_attempts.c.slot_rank == 1)
                .group_by(current_attempts.c.run_id)
                .subquery()
            )
            result = await session.execute(
                select(
                    run_page.c.id,
                    run_page.c.name,
                    run_page.c.owner_user_id,
                    run_page.c.status,
                    run_page.c.created_at,
                    run_page.c.updated_at,
                    run_page.c.question_set_ids,
                    run_page.c.max_cost_usd,
                    run_page.c.judge_model_id,
                    run_page.c.judge_reasoning,
                    run_page.c.source_evaluation,
                    func.coalesce(question_summary.c.question_count, 0).label("question_count"),
                    question_summary.c.first_question,
                    attempt_summary.c.agent_ids,
                    attempt_summary.c.model_ids,
                    func.coalesce(attempt_summary.c.candidate_attempt_count, 0).label("candidate_attempt_count"),
                    func.coalesce(attempt_summary.c.completed_candidate_attempt_count, 0).label(
                        "completed_candidate_attempt_count"
                    ),
                )
                .outerjoin(question_summary, question_summary.c.run_id == run_page.c.id)
                .outerjoin(attempt_summary, attempt_summary.c.run_id == run_page.c.id)
                .order_by(run_page.c.created_at.desc(), run_page.c.id.desc())
            )
            page = list(result)

        totals = await EvaluationRunService._run_list_totals([row.id for row in page])
        return [
            EvaluationRunListItem(
                id=row.id,
                name=row.name,
                owner_user_id=row.owner_user_id,
                status=row.status,
                created_at=row.created_at,
                updated_at=row.updated_at,
                question_set_ids=row.question_set_ids,
                max_cost_usd=row.max_cost_usd,
                judge=run_judge(row),
                first_question=row.first_question,
                source_evaluation=row.source_evaluation,
                agent_ids=list(row.agent_ids or []),
                model_ids=[model for model in row.model_ids or [] if model is not None],
                question_count=int(row.question_count),
                candidate_attempt_count=int(row.candidate_attempt_count),
                completed_candidate_attempt_count=int(row.completed_candidate_attempt_count),
                total_cost=totals[row.id][0],
                total_execution_time=totals[row.id][1],
            )
            for row in page
        ], total
