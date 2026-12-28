"""Read evaluation run pages, aggregate attempts and calculate report coverage."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, NamedTuple

from sqlalchemy import (
    Select,
    and_,
    case,
    func,
    literal,
    null,
    or_,
    select,
    text,
    tuple_,
    union_all,
)

from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_spend import conversation_spend_select
from agentflow_core.database.migration_models import (
    ConversationPart,
    ConversationRun,
    EvaluationCandidateAttempt,
    EvaluationJudgeAttempt,
    EvaluationQuestion,
    EvaluationRun,
)
from agentflow_core.evals.candidate_verdicts import latest_slot_attempts, scoring_verdict
from agentflow_core.evals.execution_metrics import execution_metrics_select
from agentflow_core.evals.run_models import (
    EvaluationAttemptMetrics,
    EvaluationAttemptTokens,
    EvaluationCandidateReport,
    EvaluationModelConfig,
    EvaluationQuestionReport,
    EvaluationReportMetric,
    EvaluationReportMetricProvenance,
    EvaluationReportMetricStatus,
    EvaluationReportMetricUnit,
    EvaluationRunListItem,
    EvaluationRunReport,
    EvaluationVerdict,
)
from agentflow_core.evals.run_status import stored_run_status
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.utils.db_session import session_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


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
            literal(False).label("deterministic"),
        )
        .join(EvaluationQuestion, EvaluationQuestion.id == EvaluationCandidateAttempt.question_id)
        .where(EvaluationQuestion.run_id.in_(run_ids)),
        select(
            EvaluationQuestion.run_id,
            EvaluationJudgeAttempt.id.label("attempt_id"),
            EvaluationJudgeAttempt.status,
            EvaluationJudgeAttempt.conversation_id,
            and_(
                EvaluationJudgeAttempt.status == "completed",
                EvaluationJudgeAttempt.conversation_id.is_(None),
                EvaluationJudgeAttempt.verdict["method"].astext.in_(["tool_requirements", "verdict_match"]),
            ).label("deterministic"),
        )
        .join(EvaluationCandidateAttempt, EvaluationCandidateAttempt.id == EvaluationJudgeAttempt.candidate_attempt_id)
        .join(EvaluationQuestion, EvaluationQuestion.id == EvaluationCandidateAttempt.question_id)
        .where(EvaluationQuestion.run_id.in_(run_ids)),
    ).cte("evaluation_attempts")
    # Inlined, so the planner estimates every lookup below from the attempt tables' statistics, not a CTE's defaults.
    attempts = attempts.prefix_with("NOT MATERIALIZED")
    conversation_ids = select(attempts.c.conversation_id).where(attempts.c.conversation_id.is_not(None))
    ledger = conversation_spend_select(conversation_ids).cte("evaluation_attempt_ledger")
    executions = execution_metrics_select(conversation_ids).cte("evaluation_attempt_executions")
    unfinished = (
        (attempts.c.status.in_(("pending", "running")), literal("not finished")),
        (attempts.c.status == "unknown", literal("unknown outcome")),
    )
    completed = attempts.c.status == "completed"
    spend_gap = case(
        (attempts.c.deterministic, null()),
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
        (attempts.c.deterministic, null()),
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
        select(
            ConversationPart.conversation_id,
            func.count().filter(ConversationPart.part_type == "tool_request").label("tool_calls"),
            func.count()
            .filter(
                ConversationPart.part_type == "tool_response",
                ConversationPart.tool_name == "load_skill",
                ConversationPart.error_info.is_(None),
                ConversationPart.status == "completed",
            )
            .label("skill_loads"),
        )
        .where(
            ConversationPart.conversation_id.in_(conversation_ids),
            ConversationPart.part_type.in_(("tool_request", "tool_response")),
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
            func.coalesce(tool_calls.c.skill_loads, 0).label("skill_loads"),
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
        skill_loads=row.skill_loads,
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
            slot = (question.id, attempt.candidate_position)
            if slot not in latest or attempt.attempt_number > latest[slot].attempt_number:
                latest[slot] = attempt
    return list(latest.values())


def failed_candidate_attempts(
    questions: Iterable[EvaluationQuestion], *, include_unknown: bool, errors_only: bool = False
) -> list[EvaluationCandidateAttempt]:
    """Latest execution failures and answers whose latest judge completed with a fail verdict."""
    statuses = {"failed", "unknown"} if include_unknown else {"failed"}
    targets = []
    for attempt in latest_candidate_attempts(questions):
        if attempt.status in statuses:
            targets.append(attempt)
        elif not errors_only and attempt.status == "completed":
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
    questions: Iterable[EvaluationQuestion], *, only_verdict: EvaluationVerdict | None, errors_only: bool = False
) -> list[EvaluationCandidateAttempt]:
    """The latest slot attempts a re-judge judges again: every completed one, or those with ``only_verdict``.

    An attempt's verdict is its latest judge's verdict, the one the report scores.
    """
    targets = []
    for attempt in latest_candidate_attempts(questions):
        if attempt.status != "completed":
            continue
        judge = max(attempt.judge_attempts, key=lambda item: item.attempt_number, default=None)
        if errors_only and (judge is None or judge.status != "failed"):
            continue
        if only_verdict is not None and (
            not judge or judge.status != "completed" or not judge.verdict or judge.verdict["verdict"] != only_verdict
        ):
            continue
        targets.append(attempt)
    return targets


def _candidate_report(
    candidate_position: int,
    slots: list[tuple[EvaluationQuestion, EvaluationCandidateAttempt]],
    position_attempts: list[EvaluationCandidateAttempt],
    candidate_measures: list[_AttemptMeasures],
    scoring_judges: list[EvaluationModelConfig],
) -> EvaluationCandidateReport:
    """Score one candidate over its latest slot attempts; records each scoring judge config in ``scoring_judges``."""
    planned_count = len(slots)
    scored: list[tuple[EvaluationCandidateAttempt, str]] = []
    for _question, attempt in slots:
        scoring = scoring_verdict(attempt)
        if scoring is not None:
            judge, verdict = scoring
            scored.append((attempt, verdict))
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
        for attempt in position_attempts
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

    first_attempt = slots[0][1]
    candidate_eligible = sum(attempt.status in {"completed", "failed"} for _, attempt in slots)
    return EvaluationCandidateReport(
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
                _Contribution(item.metrics_gap, Decimal(item.total_tokens), int(item.conversation_id is not None))
                for item in candidate_measures
            ),
            unit="tokens_per_candidate_execution",
            provenance="execution_metrics",
            empty_reason="No candidate execution metrics are available.",
        ),
    )


def build_evaluation_run_report(run: EvaluationRun, measures: Mapping[str, _AttemptMeasures]) -> EvaluationRunReport:
    """Report quality per original question/candidate slot, and ledger spend and execution time per attempt."""
    attempts_by_position: dict[int, list[EvaluationCandidateAttempt]] = {}
    question_reports: list[EvaluationQuestionReport] = []
    run_measures: list[_AttemptMeasures] = []
    for question in run.questions:
        question_measures: list[_AttemptMeasures] = []
        for attempt in question.candidate_attempts:
            question_measures.append(measures[attempt.id])
            question_measures.extend(measures[judge.id] for judge in attempt.judge_attempts)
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
    for candidate_position in sorted(attempts_by_position):
        slots = latest_slot_attempts(run.questions, candidate_position)
        candidate_measures = [measures[attempt.id] for attempt in attempts_by_position[candidate_position]]
        report = _candidate_report(
            candidate_position, slots, attempts_by_position[candidate_position], candidate_measures, scoring_judges
        )
        candidates.append(report)
        planned_attempts += report.planned_attempts
        eligible_attempts += report.eligible_attempts

    return EvaluationRunReport(
        run_id=run.id,
        status=stored_run_status(run.status),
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


async def get_reports(
    runs: Sequence[EvaluationRun], *, session: AsyncSession | None = None
) -> dict[str, EvaluationRunReport]:
    """Build reports for loaded runs with one measurement query for the whole page."""
    if not runs:
        return {}
    async with session_scope(await get_database(), session) as read_session:
        rows = await read_session.execute(_attempt_measures_select([run.id for run in runs]))
    measures = {row.attempt_id: _attempt_measures(row) for row in rows}
    return {run.id: build_evaluation_run_report(run, measures) for run in runs}


async def get_attempt_metrics(
    run_id: str, *, session: AsyncSession | None = None
) -> dict[str, EvaluationAttemptMetrics]:
    """Metrics for every candidate and judge attempt of one run, keyed by attempt id, in one query."""
    async with session_scope(await get_database(), session) as read_session:
        rows = await read_session.execute(_attempt_metrics_select(run_id))
    return {row.attempt_id: _attempt_metrics(row) for row in rows}


async def _run_list_totals(
    run_ids: Sequence[str],
    *,
    session: AsyncSession | None = None,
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
    async with session_scope(await get_database(), session) as read_session:
        rows = list(await read_session.execute(groups))

    spend: dict[str, list[_Contribution]] = {run_id: [] for run_id in run_ids}
    execution_time: dict[str, list[_Contribution]] = {run_id: [] for run_id in run_ids}
    for row in rows:
        spend[row.run_id].append(_Contribution(row.spend_gap, Decimal(row.settled_usd), row.executions, row.attempts))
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


async def list_runs(
    *,
    limit: int,
    after: tuple[datetime, str] | None = None,
    include_total: bool = True,
    session: AsyncSession | None = None,
) -> tuple[list[EvaluationRunListItem], int]:
    async with session_scope(await get_database(), session) as read_session:
        public_runs = text("(evaluation_runs.agent_configuration ->> 'skill_preview') IS NULL")
        total = (
            int(await read_session.scalar(select(func.count()).select_from(EvaluationRun).where(public_runs)) or 0)
            if include_total
            else 0
        )
        page_filter = public_runs
        if after is not None:
            page_filter = and_(
                public_runs,
                tuple_(EvaluationRun.created_at, EvaluationRun.id) < tuple_(after[0], after[1]),  # type: ignore[reportArgumentType]  # SQLAlchemy stubs reject the plain values tuple_ binds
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
        result = await read_session.execute(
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

    totals = await _run_list_totals([row.id for row in page], session=session)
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
