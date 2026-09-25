"""Persistence for evaluation runs, candidate attempts, and judge attempts."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, cast
import uuid

from sqlalchemy import and_, case, func, select, update
from sqlalchemy.orm import selectinload

from framework.database.connection import get_database
from framework.database.migration_models import (
    ConversationRun,
    EvaluationCandidateAttempt,
    EvaluationJudgeAttempt,
    EvaluationQuestion,
    EvaluationQuestionSet,
    EvaluationQuestionSetItem,
    EvaluationRun,
    ExecutionMetric,
)
from framework.models.enums import ExecutionType
from framework.utils.datetime_utils import utc_now_naive


@dataclass(frozen=True)
class EvaluationCandidateAttemptUpdate:
    """Terminal state captured for one candidate execution."""

    attempt_id: str
    status: Literal["completed", "failed"]
    conversation_id: str | None = None
    error: str | None = None
    judge_attempt_updates: Sequence[EvaluationJudgeAttemptUpdate] = ()


@dataclass(frozen=True)
class EvaluationJudgeAttemptUpdate:
    """Terminal state captured for one judge execution."""

    judge_attempt_id: str
    status: Literal["completed", "failed"]
    conversation_id: str | None = None
    verdict: dict[str, str] | None = None
    error: str | None = None


@dataclass(frozen=True)
class EvaluationQuestionInput:
    """Question content captured when a new evaluation run is created."""

    question: str
    expected_answer: str


@dataclass(frozen=True)
class EvaluationQuestionSetInput:
    """Question-set content supplied by the API boundary."""

    name: str
    questions: Sequence[EvaluationQuestionInput]
    eval_environment: str | None = None


EvaluationRunStatus = Literal["running", "completed", "failed"]
EvaluationReportMetricStatus = Literal["available", "incomplete", "unavailable"]
EvaluationReportMetricProvenance = Literal["judge_verdicts", "execution_metrics"]
EvaluationReportMetricUnit = Literal[
    "ratio",
    "usd_per_eligible_attempt",
    "seconds_per_completed_attempt",
    "tokens_per_eligible_attempt",
]


@dataclass(frozen=True)
class EvaluationReportMetric:
    """One report value with its denominator and measurement source."""

    value: float | None
    unit: EvaluationReportMetricUnit
    status: EvaluationReportMetricStatus
    provenance: EvaluationReportMetricProvenance
    numerator: float | None = None
    denominator: int | None = None
    reason: str | None = None


@dataclass(frozen=True)
class EvaluationCandidateReport:
    """Report values for one candidate position in a run."""

    candidate_position: int
    agent_id: str
    model_id: str | None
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
class EvaluationRunReport:
    """Authoritative report payload derived from one persisted run."""

    run_id: str
    status: EvaluationRunStatus
    planned_attempts: int
    eligible_attempts: int
    candidates: Sequence[EvaluationCandidateReport]


@dataclass(frozen=True)
class _ExecutionMetricAggregate:
    """The bounded aggregate read used to populate candidate metrics."""

    total_cost: float
    total_tokens: int
    root_duration_ms: int
    successful_root_duration_rows: int


def _report_metric(
    *,
    value: float | None,
    unit: EvaluationReportMetricUnit,
    status: EvaluationReportMetricStatus,
    numerator: float | None,
    denominator: int | None,
    provenance: EvaluationReportMetricProvenance,
    reason: str | None = None,
) -> EvaluationReportMetric:
    return EvaluationReportMetric(
        value=value,
        unit=unit,
        status=status,
        numerator=numerator,
        denominator=denominator,
        provenance=provenance,
        reason=reason,
    )


def _report_ratio_metric(
    *,
    numerator: int,
    denominator: int,
    attempts_complete: bool,
    empty_reason: str,
) -> EvaluationReportMetric:
    if denominator == 0:
        return _report_metric(
            value=None,
            unit="ratio",
            status="unavailable",
            numerator=None,
            denominator=None,
            provenance="judge_verdicts",
            reason=empty_reason,
        )
    if not attempts_complete:
        return _report_metric(
            value=None,
            unit="ratio",
            status="incomplete",
            numerator=None,
            denominator=denominator,
            provenance="judge_verdicts",
            reason="Run has pending candidate attempts.",
        )
    return _report_metric(
        value=numerator / denominator,
        unit="ratio",
        status="available",
        numerator=float(numerator),
        denominator=denominator,
        provenance="judge_verdicts",
    )


def build_evaluation_run_report(
    run: EvaluationRun,
    execution_metrics: dict[str, _ExecutionMetricAggregate],
) -> EvaluationRunReport:
    """Build report values from persisted attempts and one aggregate metric read."""

    planned_attempts = 0
    eligible_attempts = 0
    candidates: list[EvaluationCandidateReport] = []

    attempts_by_position: dict[int, list[EvaluationCandidateAttempt]] = {}
    for question in run.questions:
        for attempt in question.candidate_attempts:
            attempts_by_position.setdefault(attempt.candidate_position, []).append(attempt)

    for candidate_position, attempts in sorted(attempts_by_position.items()):
        planned_count = len(attempts)
        eligible = [attempt for attempt in attempts if attempt.status in {"completed", "failed"}]
        attempts_complete = len(eligible) == planned_count
        scored = [
            attempt
            for attempt in eligible
            if len(attempt.judge_attempts) == 1
            and attempt.judge_attempts[0].status == "completed"
            and attempt.judge_attempts[0].verdict is not None
            and attempt.judge_attempts[0].verdict.get("verdict") in {"pass", "fail"}
        ]
        passed = [attempt for attempt in scored if attempt.judge_attempts[0].verdict.get("verdict") == "pass"]
        failed = [attempt for attempt in scored if attempt.judge_attempts[0].verdict.get("verdict") == "fail"]

        metric_values = [
            execution_metrics[attempt.conversation_id]
            for attempt in eligible
            if attempt.conversation_id in execution_metrics
        ]
        metrics_complete = len(metric_values) == len(eligible)
        cost_numerator = sum(metric.total_cost for metric in metric_values)
        token_numerator = sum(metric.total_tokens for metric in metric_values)
        successful_root_duration_rows = sum(metric.successful_root_duration_rows for metric in metric_values)
        duration_numerator_ms = sum(metric.root_duration_ms for metric in metric_values)

        quality_denominator = planned_count
        scored_count = len(scored)
        planned_success = _report_ratio_metric(
            numerator=len(passed),
            denominator=quality_denominator,
            attempts_complete=attempts_complete,
            empty_reason="No planned candidate attempts.",
        )
        conditional_accuracy = _report_ratio_metric(
            numerator=len(passed),
            denominator=scored_count,
            attempts_complete=attempts_complete,
            empty_reason="No completed judge verdicts.",
        )
        scoring_coverage = _report_ratio_metric(
            numerator=scored_count,
            denominator=quality_denominator,
            attempts_complete=attempts_complete,
            empty_reason="No planned candidate attempts.",
        )
        metric_reason = (
            None
            if attempts_complete and metrics_complete
            else "Run has pending candidate attempts."
            if not attempts_complete
            else "Execution metrics are missing for one or more eligible attempts."
        )
        metric_status: EvaluationReportMetricStatus = (
            "available"
            if attempts_complete and metrics_complete and quality_denominator
            else "incomplete"
            if quality_denominator
            else "unavailable"
        )
        cost = _report_metric(
            value=(cost_numerator / quality_denominator) if metric_status == "available" else None,
            unit="usd_per_eligible_attempt",
            status=metric_status,
            numerator=cost_numerator if metric_status == "available" else None,
            denominator=quality_denominator or None,
            provenance="execution_metrics",
            reason=metric_reason or ("No eligible candidate attempts." if not quality_denominator else None),
        )
        tokens = _report_metric(
            value=(token_numerator / quality_denominator) if metric_status == "available" else None,
            unit="tokens_per_eligible_attempt",
            status=metric_status,
            numerator=float(token_numerator) if metric_status == "available" else None,
            denominator=quality_denominator or None,
            provenance="execution_metrics",
            reason=metric_reason or ("No eligible candidate attempts." if not quality_denominator else None),
        )
        latency_status: EvaluationReportMetricStatus
        if not quality_denominator:
            latency_status = "unavailable"
        elif not attempts_complete or not metrics_complete:
            latency_status = "incomplete"
        elif successful_root_duration_rows == 0:
            latency_status = "unavailable"
        else:
            latency_status = "available"
        latency = _report_metric(
            value=(duration_numerator_ms / successful_root_duration_rows / 1000)
            if latency_status == "available"
            else None,
            unit="seconds_per_completed_attempt",
            status=latency_status,
            numerator=(duration_numerator_ms / 1000) if latency_status == "available" else None,
            denominator=successful_root_duration_rows or None,
            provenance="execution_metrics",
            reason=(
                "No eligible candidate attempts."
                if not quality_denominator
                else "Run has pending candidate attempts."
                if not attempts_complete
                else "Execution metrics are missing for one or more eligible attempts."
                if not metrics_complete
                else "No completed execution metrics."
                if successful_root_duration_rows == 0
                else None
            ),
        )

        first_attempt = attempts[0]
        candidates.append(
            EvaluationCandidateReport(
                candidate_position=candidate_position,
                agent_id=first_attempt.agent_id,
                model_id=first_attempt.model_id,
                planned_attempts=planned_count,
                eligible_attempts=quality_denominator,
                scored_attempts=scored_count,
                passed_attempts=len(passed),
                failed_attempts=len(failed),
                planned_task_success=planned_success,
                conditional_accuracy=conditional_accuracy,
                scoring_coverage=scoring_coverage,
                cost=cost,
                latency=latency,
                tokens=tokens,
            )
        )
        planned_attempts += planned_count
        eligible_attempts += quality_denominator

    return EvaluationRunReport(
        run_id=run.id,
        status=run.status,
        planned_attempts=planned_attempts,
        eligible_attempts=eligible_attempts,
        candidates=candidates,
    )


class EvaluationQuestionSetNotFoundError(LookupError):
    """The requested question set is not owned by the caller."""


class EvaluationRunService:
    """Own evaluation-run persistence without owning agent execution."""

    @staticmethod
    def _new_id(prefix: str) -> str:
        return f"{prefix}_{uuid.uuid4().hex[:24]}"

    @staticmethod
    async def create_run(
        *,
        owner_user_id: str,
        question_set_ids: Sequence[str],
        agent_id: str,
        model_ids: Sequence[str],
        judge_agent_id: str,
        judge_model_id: str,
    ) -> str:
        """Create one run and its complete question-model attempt matrix."""
        if not question_set_ids or not agent_id or not model_ids or not judge_agent_id or not judge_model_id:
            raise ValueError("Evaluation run must contain at least one question set, one agent, and one model")
        if len(set(question_set_ids)) != len(question_set_ids):
            raise ValueError("Evaluation run question sets must not contain duplicates")

        now = utc_now_naive()
        run_id = EvaluationRunService._new_id("eval")

        async with (await get_database()).async_session_factory() as session, session.begin():
            question_sets = list(
                await session.scalars(
                    select(EvaluationQuestionSet)
                    .where(
                        EvaluationQuestionSet.id.in_(question_set_ids),
                        EvaluationQuestionSet.owner_user_id == owner_user_id,
                    )
                    .options(selectinload(EvaluationQuestionSet.questions))
                    .with_for_update()
                )
            )
            question_sets_by_id = {question_set.id: question_set for question_set in question_sets}
            missing_question_set_id = next(
                (question_set_id for question_set_id in question_set_ids if question_set_id not in question_sets_by_id),
                None,
            )
            if missing_question_set_id is not None:
                raise EvaluationQuestionSetNotFoundError(missing_question_set_id)
            ordered_question_sets = [question_sets_by_id[question_set_id] for question_set_id in question_set_ids]
            run = EvaluationRun(
                id=run_id,
                owner_user_id=owner_user_id,
                status="running",
                question_set_ids=list(question_set_ids),
                created_at=now,
                updated_at=now,
            )
            session.add(run)

            question_rows = [
                EvaluationQuestion(
                    id=EvaluationRunService._new_id("question"),
                    run_id=run_id,
                    position=position,
                    question=item.question,
                    expected_answer=item.expected_answer,
                    eval_environment=question_set.eval_environment,
                )
                for position, (question_set, item) in enumerate(
                    (question_set, item) for question_set in ordered_question_sets for item in question_set.questions
                )
            ]
            session.add_all(question_rows)
            await session.flush()

            candidate_rows = [
                EvaluationCandidateAttempt(
                    id=EvaluationRunService._new_id("attempt"),
                    question_id=question.id,
                    agent_id=agent_id,
                    model_id=model_id,
                    candidate_position=candidate_position,
                    attempt_number=1,
                    status="pending",
                    created_at=now,
                    updated_at=now,
                )
                for question in question_rows
                for candidate_position, model_id in enumerate(model_ids)
            ]
            session.add_all(candidate_rows)
            await session.flush()
            session.add_all(
                [
                    EvaluationJudgeAttempt(
                        id=EvaluationRunService._new_id("judge"),
                        candidate_attempt_id=attempt.id,
                        judge_agent_id=judge_agent_id,
                        model_id=judge_model_id,
                        attempt_number=1,
                        status="pending",
                        created_at=now,
                        updated_at=now,
                    )
                    for attempt in candidate_rows
                ]
            )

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
                            question=item.question,
                            expected_answer=item.expected_answer,
                        )
                        for position, item in enumerate(question_set.questions)
                    ],
                )
                for question_set_id, question_set in zip(question_set_ids, question_sets, strict=True)
            )
        return question_set_ids

    @staticmethod
    async def get_question_set(*, question_set_id: str, owner_user_id: str) -> EvaluationQuestionSet | None:
        database = await get_database()
        async with database.async_session_factory() as session:
            return await session.scalar(
                select(EvaluationQuestionSet)
                .where(
                    EvaluationQuestionSet.id == question_set_id,
                    EvaluationQuestionSet.owner_user_id == owner_user_id,
                )
                .options(selectinload(EvaluationQuestionSet.questions))
            )

    @staticmethod
    async def list_question_sets(
        *, owner_user_id: str, limit: int, offset: int
    ) -> tuple[list[EvaluationQuestionSet], int]:
        database = await get_database()
        async with database.async_session_factory() as session:
            where_clause = EvaluationQuestionSet.owner_user_id == owner_user_id
            total = int(
                await session.scalar(select(func.count()).select_from(EvaluationQuestionSet).where(where_clause)) or 0
            )
            result = await session.scalars(
                select(EvaluationQuestionSet)
                .where(where_clause)
                .options(selectinload(EvaluationQuestionSet.questions))
                .order_by(EvaluationQuestionSet.updated_at.desc(), EvaluationQuestionSet.id.desc())
                .limit(limit)
                .offset(offset)
            )
            return list(result), total

    @staticmethod
    async def replace_question_set(
        *, owner_user_id: str, question_set_id: str, question_set: EvaluationQuestionSetInput
    ) -> bool:
        """Replace a set's editable content without changing existing run snapshots."""
        if not question_set.name or not question_set.questions:
            raise ValueError("Evaluation question set must contain a name and at least one question")

        now = utc_now_naive()
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            existing = await session.scalar(
                select(EvaluationQuestionSet)
                .where(
                    EvaluationQuestionSet.id == question_set_id,
                    EvaluationQuestionSet.owner_user_id == owner_user_id,
                )
                .options(selectinload(EvaluationQuestionSet.questions))
                .with_for_update()
            )
            if existing is None:
                return False
            existing.name = question_set.name
            existing.updated_at = now
            existing.questions.clear()
            await session.flush()
            existing.questions.extend(
                EvaluationQuestionSetItem(
                    id=EvaluationRunService._new_id("question_set_item"),
                    position=position,
                    question=item.question,
                    expected_answer=item.expected_answer,
                )
                for position, item in enumerate(question_set.questions)
            )
        return True

    @staticmethod
    async def delete_question_set(*, owner_user_id: str, question_set_id: str) -> bool:
        """Delete an owned question set while preserving any run snapshots."""
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            existing = await session.scalar(
                select(EvaluationQuestionSet)
                .where(
                    EvaluationQuestionSet.id == question_set_id,
                    EvaluationQuestionSet.owner_user_id == owner_user_id,
                )
                .with_for_update()
            )
            if existing is None:
                return False
            await session.delete(existing)
        return True

    @staticmethod
    async def finish_run(
        *,
        run_id: str,
        owner_user_id: str,
        attempt_updates: Sequence[EvaluationCandidateAttemptUpdate],
    ) -> None:
        """Persist all candidate outcomes and close the run in one transaction."""
        if not attempt_updates:
            raise ValueError("Evaluation run must contain at least one attempt outcome")

        now = utc_now_naive()
        statuses = {update.status for update in attempt_updates}
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            run = await session.scalar(
                select(EvaluationRun)
                .where(
                    EvaluationRun.id == run_id,
                    EvaluationRun.owner_user_id == owner_user_id,
                )
                .with_for_update()
            )
            if run is None:
                raise ValueError(f"Evaluation run '{run_id}' was not found")
            current_status = cast(str, run.status)
            if current_status != "running":
                raise ValueError(f"Evaluation run '{run_id}' is already {current_status}")

            attempt_ids = [item.attempt_id for item in attempt_updates]
            if len(set(attempt_ids)) != len(attempt_ids):
                raise ValueError("Evaluation run outcome updates must contain each attempt exactly once")
            expected_attempt_ids = set(
                await session.scalars(
                    select(EvaluationCandidateAttempt.id)
                    .join(EvaluationQuestion, EvaluationQuestion.id == EvaluationCandidateAttempt.question_id)
                    .where(EvaluationQuestion.run_id == run_id)
                )
            )
            if set(attempt_ids) != expected_attempt_ids:
                raise ValueError("Evaluation run outcome updates must match the run's attempts exactly")

            judge_updates = [
                judge_update
                for attempt_update in attempt_updates
                for judge_update in attempt_update.judge_attempt_updates
            ]
            expected_judge_attempt_rows = (
                await session.execute(
                    select(EvaluationJudgeAttempt.id, EvaluationJudgeAttempt.candidate_attempt_id)
                    .join(
                        EvaluationCandidateAttempt,
                        EvaluationCandidateAttempt.id == EvaluationJudgeAttempt.candidate_attempt_id,
                    )
                    .join(EvaluationQuestion, EvaluationQuestion.id == EvaluationCandidateAttempt.question_id)
                    .where(EvaluationQuestion.run_id == run_id)
                )
            ).all()
            judge_attempt_owner = {row.id: row.candidate_attempt_id for row in expected_judge_attempt_rows}
            for attempt_update in attempt_updates:
                candidate_judge_updates = list(attempt_update.judge_attempt_updates)
                candidate_judge_ids = [update.judge_attempt_id for update in candidate_judge_updates]
                expected_candidate_judge_ids = {
                    judge_attempt_id
                    for judge_attempt_id, candidate_attempt_id in judge_attempt_owner.items()
                    if candidate_attempt_id == attempt_update.attempt_id
                }
                if len(set(candidate_judge_ids)) != len(candidate_judge_ids):
                    raise ValueError(
                        f"Evaluation candidate '{attempt_update.attempt_id}' must contain each judge attempt "
                        "exactly once"
                    )
                if set(candidate_judge_ids) != expected_candidate_judge_ids:
                    raise ValueError(
                        f"Evaluation candidate '{attempt_update.attempt_id}' judge outcomes must match "
                        "its judge attempts"
                    )

            expected_judge_attempt_ids = set(judge_attempt_owner)
            for judge_update in judge_updates:
                if judge_update.status == "completed" and judge_update.verdict is None:
                    raise ValueError("Completed evaluation judge outcomes must include a verdict")

            await session.execute(
                update(EvaluationCandidateAttempt),
                [
                    {
                        "id": item.attempt_id,
                        "status": item.status,
                        "conversation_id": item.conversation_id,
                        "error": item.error,
                        "updated_at": now,
                    }
                    for item in attempt_updates
                ],
            )
            if judge_updates:
                await session.execute(
                    update(EvaluationJudgeAttempt),
                    [
                        {
                            "id": item.judge_attempt_id,
                            "status": item.status,
                            "conversation_id": item.conversation_id,
                            "verdict": item.verdict,
                            "error": item.error,
                            "updated_at": now,
                        }
                        for item in judge_updates
                    ],
                )
            judge_statuses = {update.status for update in judge_updates}
            run_status = (
                "completed"
                if statuses == {"completed"} and (not expected_judge_attempt_ids or judge_statuses == {"completed"})
                else "failed"
            )
            run.status = run_status
            run.updated_at = now

    @staticmethod
    async def get_run(*, run_id: str, owner_user_id: str) -> EvaluationRun | None:
        database = await get_database()
        async with database.async_session_factory() as session:
            return await session.scalar(
                select(EvaluationRun)
                .where(
                    EvaluationRun.id == run_id,
                    EvaluationRun.owner_user_id == owner_user_id,
                )
                .options(
                    selectinload(EvaluationRun.questions)
                    .selectinload(EvaluationQuestion.candidate_attempts)
                    .selectinload(EvaluationCandidateAttempt.judge_attempts)
                )
            )

    @staticmethod
    async def get_report(*, run_id: str, owner_user_id: str) -> EvaluationRunReport | None:
        """Return one run report using a fixed number of tenant-local queries."""
        run = await EvaluationRunService.get_run(run_id=run_id, owner_user_id=owner_user_id)
        if run is None:
            return None

        conversation_ids = [
            attempt.conversation_id
            for question in run.questions
            for attempt in question.candidate_attempts
            if attempt.conversation_id is not None
        ]
        execution_metrics: dict[str, _ExecutionMetricAggregate] = {}
        if conversation_ids:
            database = await get_database()
            async with database.async_session_factory() as session:
                successful_root_duration = and_(
                    ConversationRun.id.is_not(None),
                    ConversationRun.status == "completed",
                    ExecutionMetric.success.is_(True),
                    ExecutionMetric.duration_ms.is_not(None),
                )
                result = await session.execute(
                    select(
                        ExecutionMetric.conversation_id,
                        func.coalesce(func.sum(ExecutionMetric.total_cost), 0).label("total_cost"),
                        func.coalesce(func.sum(ExecutionMetric.total_tokens), 0).label("total_tokens"),
                        func.coalesce(
                            func.sum(
                                case(
                                    (successful_root_duration, ExecutionMetric.duration_ms),
                                    else_=0,
                                )
                            ),
                            0,
                        ).label("root_duration_ms"),
                        func.coalesce(
                            func.sum(
                                case(
                                    (successful_root_duration, 1),
                                    else_=0,
                                )
                            ),
                            0,
                        ).label("successful_root_duration_rows"),
                    )
                    .outerjoin(
                        ConversationRun,
                        and_(
                            ConversationRun.conversation_id == ExecutionMetric.conversation_id,
                            ConversationRun.root_call_id == ExecutionMetric.call_id,
                        ),
                    )
                    .where(
                        ExecutionMetric.conversation_id.in_(conversation_ids),
                        ExecutionMetric.execution_type == ExecutionType.AGENT.value,
                    )
                    .group_by(ExecutionMetric.conversation_id)
                )
                for row in result:
                    execution_metrics[row.conversation_id] = _ExecutionMetricAggregate(
                        total_cost=float(row.total_cost),
                        total_tokens=int(row.total_tokens),
                        root_duration_ms=int(row.root_duration_ms),
                        successful_root_duration_rows=int(row.successful_root_duration_rows),
                    )

        return build_evaluation_run_report(run, execution_metrics)

    @staticmethod
    async def list_runs(
        *,
        owner_user_id: str,
        limit: int,
        offset: int,
    ) -> tuple[list[EvaluationRun], int]:
        database = await get_database()
        async with database.async_session_factory() as session:
            where_clause = EvaluationRun.owner_user_id == owner_user_id
            total = int(await session.scalar(select(func.count()).select_from(EvaluationRun).where(where_clause)) or 0)
            result = await session.scalars(
                select(EvaluationRun)
                .where(where_clause)
                .options(
                    selectinload(EvaluationRun.questions)
                    .selectinload(EvaluationQuestion.candidate_attempts)
                    .selectinload(EvaluationCandidateAttempt.judge_attempts)
                )
                .order_by(EvaluationRun.created_at.desc(), EvaluationRun.id.desc())
                .limit(limit)
                .offset(offset)
            )
            return list(result), total
