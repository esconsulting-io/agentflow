"""Persistence for evaluation runs, candidate attempts, and judge attempts."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import json
from typing import Any, Literal, cast
import uuid

from sqlalchemy import and_, case, func, or_, select, text, update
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
from framework.identity.principal import AuthenticatedPrincipal
from framework.models.enums import ExecutionType
from framework.utils.datetime_utils import utc_now_naive


@dataclass(frozen=True)
class EvaluationCandidateAttemptUpdate:
    """Terminal state captured for one candidate execution."""

    attempt_id: str
    status: Literal["completed", "failed", "unknown"]
    conversation_id: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class EvaluationJudgeAttemptUpdate:
    """Terminal state captured for one judge execution."""

    judge_attempt_id: str
    status: Literal["completed", "failed", "unknown"]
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


EvaluationRunStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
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


def build_evaluation_run_report(
    run: EvaluationRun,
    execution_metrics: dict[str, _ExecutionMetricAggregate],
) -> EvaluationRunReport:
    """Report quality per original question/model slot and spend per actual call."""
    attempts_by_slot: dict[tuple[int, str], list[EvaluationCandidateAttempt]] = {}
    attempts_by_position: dict[int, list[EvaluationCandidateAttempt]] = {}
    for question in run.questions:
        for attempt in question.candidate_attempts:
            attempts_by_slot.setdefault((attempt.candidate_position, question.id), []).append(attempt)
            attempts_by_position.setdefault(attempt.candidate_position, []).append(attempt)

    planned_attempts = 0
    eligible_attempts = 0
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
        for _, attempt in slots:
            if attempt.status != "completed" or not attempt.judge_attempts:
                continue
            judge = max(attempt.judge_attempts, key=lambda item: item.attempt_number)
            verdict = judge.verdict.get("verdict") if judge.status == "completed" and judge.verdict else None
            if verdict in {"pass", "fail"}:
                scored.append((attempt, verdict))

        passed_count = sum(verdict == "pass" for _, verdict in scored)
        failed_count = sum(verdict == "fail" for _, verdict in scored)
        scored_count = len(scored)
        has_active_attempts = any(
            attempt.status in {"pending", "running"}
            or any(judge.status in {"pending", "running"} for judge in attempt.judge_attempts)
            for _, attempt in slots
        )
        quality_complete = scored_count == planned_count and not has_active_attempts
        planned_success = _report_metric(
            value=passed_count / planned_count if quality_complete else None,
            unit="ratio",
            status="available" if quality_complete else "incomplete",
            numerator=float(passed_count) if quality_complete else None,
            denominator=planned_count,
            provenance="judge_verdicts",
            reason=None
            if quality_complete
            else "One or more planned question/model slots has no completed judge verdict.",
        )
        conditional_accuracy = _report_metric(
            value=passed_count / scored_count if scored_count else None,
            unit="ratio",
            status="available" if scored_count else "incomplete" if has_active_attempts else "unavailable",
            numerator=float(passed_count) if scored_count else None,
            denominator=scored_count or None,
            provenance="judge_verdicts",
            reason=None if scored_count else "No completed judge verdicts.",
        )
        scoring_coverage = _report_metric(
            value=scored_count / planned_count if not has_active_attempts else None,
            unit="ratio",
            status="available" if not has_active_attempts else "incomplete",
            numerator=float(scored_count) if not has_active_attempts else None,
            denominator=planned_count,
            provenance="judge_verdicts",
            reason=None if not has_active_attempts else "Evaluation attempts are still running.",
        )

        all_attempts = attempts_by_position[candidate_position]
        metric_values = [
            execution_metrics[attempt.conversation_id]
            for attempt in all_attempts
            if attempt.conversation_id in execution_metrics
        ]
        has_unreported_conversation = any(
            attempt.conversation_id is not None and attempt.conversation_id not in execution_metrics
            for attempt in all_attempts
        )
        metrics_incomplete = run.status in {"queued", "running"} or has_unreported_conversation
        cost_numerator = sum(metric.total_cost for metric in metric_values)
        token_numerator = sum(metric.total_tokens for metric in metric_values)
        successful_root_duration_rows = sum(metric.successful_root_duration_rows for metric in metric_values)
        duration_numerator_ms = sum(metric.root_duration_ms for metric in metric_values)
        call_count = len(metric_values)
        metric_status: EvaluationReportMetricStatus = (
            "incomplete" if metrics_incomplete else "available" if call_count else "unavailable"
        )
        metrics_reason = (
            "Execution metrics are not available for every recorded candidate conversation."
            if metrics_incomplete
            else "No candidate execution metrics are available."
            if not call_count
            else None
        )
        cost = _report_metric(
            value=cost_numerator / call_count if call_count and not metrics_incomplete else None,
            unit="usd_per_eligible_attempt",
            status=metric_status,
            numerator=cost_numerator if call_count and not metrics_incomplete else None,
            denominator=call_count or None,
            provenance="execution_metrics",
            reason=metrics_reason,
        )
        tokens = _report_metric(
            value=token_numerator / call_count if call_count and not metrics_incomplete else None,
            unit="tokens_per_eligible_attempt",
            status=metric_status,
            numerator=float(token_numerator) if call_count and not metrics_incomplete else None,
            denominator=call_count or None,
            provenance="execution_metrics",
            reason=metrics_reason,
        )
        latency_status: EvaluationReportMetricStatus = (
            "incomplete" if metrics_incomplete else "available" if successful_root_duration_rows else "unavailable"
        )
        latency = _report_metric(
            value=duration_numerator_ms / successful_root_duration_rows / 1000
            if latency_status == "available"
            else None,
            unit="seconds_per_completed_attempt",
            status=latency_status,
            numerator=duration_numerator_ms / 1000 if latency_status == "available" else None,
            denominator=successful_root_duration_rows or None,
            provenance="execution_metrics",
            reason=metrics_reason
            or ("No successful root execution durations are available." if not successful_root_duration_rows else None),
        )

        first_attempt = slots[0][1]
        candidate_eligible = sum(attempt.status in {"completed", "failed"} for _, attempt in slots)
        candidates.append(
            EvaluationCandidateReport(
                candidate_position=candidate_position,
                agent_id=first_attempt.agent_id,
                model_id=first_attempt.model_id,
                planned_attempts=planned_count,
                eligible_attempts=candidate_eligible,
                scored_attempts=scored_count,
                passed_attempts=passed_count,
                failed_attempts=failed_count,
                planned_task_success=planned_success,
                conditional_accuracy=conditional_accuracy,
                scoring_coverage=scoring_coverage,
                cost=cost,
                latency=latency,
                tokens=tokens,
            )
        )
        planned_attempts += planned_count
        eligible_attempts += candidate_eligible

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
    def _principal_snapshot(principal: AuthenticatedPrincipal) -> dict[str, object]:
        return principal.model_dump(
            mode="json",
            exclude_computed_fields=True,
            exclude={"raw_token", "runtime_budget_context"},
        )

    @staticmethod
    def _fingerprint(value: dict[str, Any]) -> str:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    async def _existing_job_config(
        *, owner_user_id: str, tenant_id: str, idempotency_key: str, request_fingerprint: str
    ) -> dict[str, Any] | None:
        job = await find_job_by_idempotency_key(
            user_id=owner_user_id,
            tenant_id=tenant_id,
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
        owner_user_id: str,
        tenant_id: str,
        idempotency_key: str,
        request_fingerprint: str,
        item_key: str,
    ) -> str | None:
        config = await EvaluationRunService._existing_job_config(
            owner_user_id=owner_user_id,
            tenant_id=tenant_id,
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
        owner_user_id: str,
        execution_principal: AuthenticatedPrincipal,
        work_items: Sequence[dict[str, str]],
        idempotency_key: str,
        request_fingerprint: str,
    ) -> None:
        budget_context = execution_principal.runtime_budget_context
        if budget_context is None:
            raise ValueError("Evaluation work requires the caller's budget context")
        await create_job_in_session(
            session,
            job_id=job_id,
            user_id=owner_user_id,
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
                        {
                            "result_item_key": next(iter(work_items[0])),
                            "result_id": next(iter(work_items[0].values())),
                        }
                        if len(work_items) == 1
                        else {}
                    ),
                },
                budget_context=budget_context.model_dump(mode="json", by_alias=True),
            ),
        )

    @staticmethod
    async def _owned_run(session: Any, *, run_id: str, owner_user_id: str) -> EvaluationRun:
        run = await session.scalar(
            select(EvaluationRun)
            .where(EvaluationRun.id == run_id, EvaluationRun.owner_user_id == owner_user_id)
            .with_for_update()
        )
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
    async def create_run(
        *,
        owner_user_id: str,
        question_set_ids: Sequence[str],
        agent_id: str,
        model_ids: Sequence[str],
        judge_agent_id: str,
        judge_model_id: str,
        execution_principal: AuthenticatedPrincipal,
        idempotency_key: str,
    ) -> str:
        """Create one run and its complete question-model attempt matrix."""
        if (
            not question_set_ids
            or not agent_id
            or not model_ids
            or not judge_agent_id
            or not judge_model_id
            or execution_principal.user_id != owner_user_id
            or execution_principal.runtime_budget_context is None
        ):
            raise ValueError("Evaluation run must contain at least one question set, one agent, and one model")
        if len(set(question_set_ids)) != len(question_set_ids):
            raise ValueError("Evaluation run question sets must not contain duplicates")

        now = utc_now_naive()
        run_id = EvaluationRunService._new_id("eval")
        job_id = EvaluationRunService._new_id("evaljob")
        job_key = f"evaluation:create:{idempotency_key}"
        fingerprint = EvaluationRunService._fingerprint(
            {
                "question_set_ids": list(question_set_ids),
                "agent_id": agent_id,
                "model_ids": list(model_ids),
                "judge_agent_id": judge_agent_id,
                "judge_model_id": judge_model_id,
            }
        )
        existing = await EvaluationRunService._existing_job_config(
            owner_user_id=owner_user_id,
            tenant_id=execution_principal.tenant_name,
            idempotency_key=job_key,
            request_fingerprint=fingerprint,
        )
        if existing is not None:
            existing_run_id = existing["run_id"]
            if not isinstance(existing_run_id, str) or not existing_run_id:
                raise RuntimeError("Existing evaluation job is missing its run ID")
            return existing_run_id

        try:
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
                    (
                        question_set_id
                        for question_set_id in question_set_ids
                        if question_set_id not in question_sets_by_id
                    ),
                    None,
                )
                if missing_question_set_id is not None:
                    raise EvaluationQuestionSetNotFoundError(missing_question_set_id)
                ordered_question_sets = [question_sets_by_id[question_set_id] for question_set_id in question_set_ids]
                run = EvaluationRun(
                    id=run_id,
                    owner_user_id=owner_user_id,
                    status="queued",
                    active_job_id=job_id,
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
                        (question_set, item)
                        for question_set in ordered_question_sets
                        for item in question_set.questions
                    )
                ]
                if not question_rows:
                    raise ValueError("Selected question sets contain no questions")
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
                judge_rows = [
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
                session.add_all(judge_rows)
                await EvaluationRunService._enqueue_work(
                    session,
                    job_id=job_id,
                    run_id=run_id,
                    owner_user_id=owner_user_id,
                    execution_principal=execution_principal,
                    work_items=[{"candidate_attempt_id": attempt.id} for attempt in candidate_rows],
                    idempotency_key=job_key,
                    request_fingerprint=fingerprint,
                )
        except IntegrityError as exc:
            existing = await EvaluationRunService._existing_job_config(
                owner_user_id=owner_user_id,
                tenant_id=execution_principal.tenant_name,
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
    async def start_candidate_attempt(
        *, run_id: str, owner_user_id: str, ownership: BatchJobOwnership, attempt_id: str
    ) -> bool:
        now = utc_now_naive()
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            await EvaluationRunService._require_processing_claim(session, ownership)
            run = await EvaluationRunService._owned_run(session, run_id=run_id, owner_user_id=owner_user_id)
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
                            updated_at=now,
                        )
                    )
                    await EvaluationRunService._refresh_run_status(session, run)
                return False
            attempt.status = "running"
            attempt.error = None
            attempt.updated_at = now
            run.status = "running"
            run.updated_at = now
            return True

    @staticmethod
    async def record_candidate_attempt(
        *, run_id: str, owner_user_id: str, ownership: BatchJobOwnership, outcome: EvaluationCandidateAttemptUpdate
    ) -> None:
        now = utc_now_naive()
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            await EvaluationRunService._require_processing_claim(session, ownership)
            run = await EvaluationRunService._owned_run(session, run_id=run_id, owner_user_id=owner_user_id)
            if cast(str | None, run.active_job_id) != ownership.job_id:
                raise ValueError("Evaluation worker no longer owns the active run")
            attempt = await EvaluationRunService._owned_candidate(
                session,
                run_id=run_id,
                attempt_id=outcome.attempt_id,
            )
            if cast(str, attempt.status) != "running":
                raise ValueError(f"Evaluation candidate attempt '{outcome.attempt_id}' is not running")
            if outcome.status == "completed" and outcome.conversation_id is None:
                raise ValueError("Completed candidate attempts require a conversation")
            attempt.status = outcome.status
            attempt.conversation_id = outcome.conversation_id
            attempt.error = outcome.error
            attempt.updated_at = now
            if outcome.status != "completed":
                await session.execute(
                    update(EvaluationJudgeAttempt)
                    .where(
                        EvaluationJudgeAttempt.candidate_attempt_id == attempt.id,
                        EvaluationJudgeAttempt.status == "pending",
                    )
                    .values(
                        status="not_run", error="Candidate did not complete; the judge was not run.", updated_at=now
                    )
                )
            await EvaluationRunService._refresh_run_status(session, run)

    @staticmethod
    async def start_judge_attempt(
        *, run_id: str, owner_user_id: str, ownership: BatchJobOwnership, judge_attempt_id: str
    ) -> bool:
        now = utc_now_naive()
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            await EvaluationRunService._require_processing_claim(session, ownership)
            run = await EvaluationRunService._owned_run(session, run_id=run_id, owner_user_id=owner_user_id)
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
                    judge.updated_at = now
                    await EvaluationRunService._refresh_run_status(session, run)
                return False
            judge.status = "running"
            judge.error = None
            judge.updated_at = now
            run.status = "running"
            run.updated_at = now
            return True

    @staticmethod
    async def record_judge_attempt(
        *, run_id: str, owner_user_id: str, ownership: BatchJobOwnership, outcome: EvaluationJudgeAttemptUpdate
    ) -> None:
        if outcome.status == "completed" and (outcome.verdict is None or outcome.conversation_id is None):
            raise ValueError("Completed judge attempts require a verdict and conversation")
        now = utc_now_naive()
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            await EvaluationRunService._require_processing_claim(session, ownership)
            run = await EvaluationRunService._owned_run(session, run_id=run_id, owner_user_id=owner_user_id)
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
            judge.error = outcome.error
            judge.updated_at = now
            await EvaluationRunService._refresh_run_status(session, run)

    @staticmethod
    async def fail_run(
        *,
        run_id: str,
        owner_user_id: str,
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
            run = await EvaluationRunService._owned_run(session, run_id=run_id, owner_user_id=owner_user_id)
            run_status = cast(str, run.status)
            active_job_id = cast(str | None, run.active_job_id)
            if active_job_id != job_id or run_status not in {"queued", "running"}:
                if job_was_already_failed and run_status == "failed" and active_job_id is None:
                    return True
                if job_was_already_failed:
                    return False
                raise ValueError("Evaluation run no longer matches the job being failed")
            question_ids = select(EvaluationQuestion.id).where(EvaluationQuestion.run_id == run_id)
            candidate_ids = select(EvaluationCandidateAttempt.id).where(
                EvaluationCandidateAttempt.question_id.in_(question_ids)
            )
            await session.execute(
                update(EvaluationCandidateAttempt)
                .where(
                    EvaluationCandidateAttempt.question_id.in_(question_ids),
                    EvaluationCandidateAttempt.status == "running",
                )
                .values(
                    status="unknown",
                    error="Worker stopped after candidate execution may have reached the provider.",
                    updated_at=now,
                )
            )
            await session.execute(
                update(EvaluationJudgeAttempt)
                .where(
                    EvaluationJudgeAttempt.candidate_attempt_id.in_(candidate_ids),
                    EvaluationJudgeAttempt.status == "running",
                )
                .values(
                    status="unknown",
                    error="Worker stopped after judge execution may have reached the provider.",
                    updated_at=now,
                )
            )
            await session.execute(
                update(EvaluationCandidateAttempt)
                .where(
                    EvaluationCandidateAttempt.question_id.in_(question_ids),
                    EvaluationCandidateAttempt.status == "pending",
                )
                .values(status="not_run", error=error, updated_at=now)
            )
            await session.execute(
                update(EvaluationJudgeAttempt)
                .where(
                    EvaluationJudgeAttempt.candidate_attempt_id.in_(candidate_ids),
                    EvaluationJudgeAttempt.status == "pending",
                )
                .values(status="not_run", error=error, updated_at=now)
            )
            run.status = "failed"
            run.active_job_id = None
            run.updated_at = now
            return True

    @staticmethod
    async def cancel_run(*, run_id: str, owner_user_id: str, job_id: str) -> bool:
        now = utc_now_naive()
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            job_status = await session.scalar(
                text("SELECT status FROM batch_jobs WHERE id = :job_id FOR UPDATE"),
                {"job_id": job_id},
            )
            if job_status is None:
                return False
            if job_status in {"queued", "processing", "submitted"}:
                if not await mark_cancelled_in_session(session, job_id):
                    return False
            elif job_status != "cancelled":
                return False

            run = await EvaluationRunService._owned_run(session, run_id=run_id, owner_user_id=owner_user_id)
            run_status = cast(str, run.status)
            active_job_id = cast(str | None, run.active_job_id)
            if active_job_id != job_id or run_status not in {"queued", "running"}:
                if job_status == "cancelled" and run_status == "cancelled" and active_job_id is None:
                    return True
                if job_status != "cancelled":
                    raise ValueError("Evaluation run no longer matches the job being cancelled")
                return False
            question_ids = select(EvaluationQuestion.id).where(EvaluationQuestion.run_id == run_id)
            candidate_ids = select(EvaluationCandidateAttempt.id).where(
                EvaluationCandidateAttempt.question_id.in_(question_ids)
            )
            await session.execute(
                update(EvaluationCandidateAttempt)
                .where(
                    EvaluationCandidateAttempt.question_id.in_(question_ids),
                    EvaluationCandidateAttempt.status == "running",
                )
                .values(status="unknown", error="Run cancelled during candidate execution.", updated_at=now)
            )
            await session.execute(
                update(EvaluationCandidateAttempt)
                .where(
                    EvaluationCandidateAttempt.question_id.in_(question_ids),
                    EvaluationCandidateAttempt.status == "pending",
                )
                .values(status="not_run", error="Run cancelled before candidate execution.", updated_at=now)
            )
            await session.execute(
                update(EvaluationJudgeAttempt)
                .where(
                    EvaluationJudgeAttempt.candidate_attempt_id.in_(candidate_ids),
                    EvaluationJudgeAttempt.status == "running",
                )
                .values(status="unknown", error="Run cancelled during judge execution.", updated_at=now)
            )
            await session.execute(
                update(EvaluationJudgeAttempt)
                .where(
                    EvaluationJudgeAttempt.candidate_attempt_id.in_(candidate_ids),
                    EvaluationJudgeAttempt.status == "pending",
                )
                .values(status="not_run", error="Run cancelled before judge execution.", updated_at=now)
            )
            run.status = "cancelled"
            run.active_job_id = None
            run.updated_at = now
            return True

    @staticmethod
    async def rerun_candidate_attempt(
        *,
        run_id: str,
        owner_user_id: str,
        source_attempt_id: str,
        execution_principal: AuthenticatedPrincipal,
        idempotency_key: str,
    ) -> str:
        if execution_principal.user_id != owner_user_id or execution_principal.runtime_budget_context is None:
            raise ValueError("Evaluation reruns require the owning user's budget context")
        job_key = f"evaluation:candidate-rerun:{run_id}:{source_attempt_id}:{idempotency_key}"
        fingerprint = EvaluationRunService._fingerprint({"run_id": run_id, "source_attempt_id": source_attempt_id})
        existing_id = await EvaluationRunService._existing_work_item_id(
            owner_user_id=owner_user_id,
            tenant_id=execution_principal.tenant_name,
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
                run = await EvaluationRunService._owned_run(session, run_id=run_id, owner_user_id=owner_user_id)
                if cast(str, run.status) in {"queued", "running"}:
                    raise ValueError("An evaluation rerun cannot be queued while its run is active")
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
                next_number = await session.scalar(
                    select(func.max(EvaluationCandidateAttempt.attempt_number)).where(
                        EvaluationCandidateAttempt.question_id == source.question_id,
                        EvaluationCandidateAttempt.model_id == source.model_id,
                    )
                )
                attempt = EvaluationCandidateAttempt(
                    id=new_attempt_id,
                    question_id=source.question_id,
                    agent_id=source.agent_id,
                    model_id=source.model_id,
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
                        model_id=judge_template.model_id,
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
                    owner_user_id=owner_user_id,
                    execution_principal=execution_principal,
                    work_items=[{"candidate_attempt_id": attempt.id}],
                    idempotency_key=job_key,
                    request_fingerprint=fingerprint,
                )
        except ValueError:
            existing_id = await EvaluationRunService._existing_work_item_id(
                owner_user_id=owner_user_id,
                tenant_id=execution_principal.tenant_name,
                idempotency_key=job_key,
                request_fingerprint=fingerprint,
                item_key="candidate_attempt_id",
            )
            if existing_id is not None:
                return existing_id
            raise
        except IntegrityError:
            existing_id = await EvaluationRunService._existing_work_item_id(
                owner_user_id=owner_user_id,
                tenant_id=execution_principal.tenant_name,
                idempotency_key=job_key,
                request_fingerprint=fingerprint,
                item_key="candidate_attempt_id",
            )
            if existing_id is not None:
                return existing_id
            raise
        return new_attempt_id

    @staticmethod
    async def rerun_judge_attempt(
        *,
        run_id: str,
        owner_user_id: str,
        source_judge_attempt_id: str,
        execution_principal: AuthenticatedPrincipal,
        idempotency_key: str,
    ) -> str:
        if execution_principal.user_id != owner_user_id or execution_principal.runtime_budget_context is None:
            raise ValueError("Evaluation reruns require the owning user's budget context")
        job_key = f"evaluation:judge-rerun:{run_id}:{source_judge_attempt_id}:{idempotency_key}"
        fingerprint = EvaluationRunService._fingerprint(
            {"run_id": run_id, "source_judge_attempt_id": source_judge_attempt_id}
        )
        existing_id = await EvaluationRunService._existing_work_item_id(
            owner_user_id=owner_user_id,
            tenant_id=execution_principal.tenant_name,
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
                run = await EvaluationRunService._owned_run(session, run_id=run_id, owner_user_id=owner_user_id)
                if run.status in {"queued", "running"}:
                    raise ValueError("An evaluation rerun cannot be queued while its run is active")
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
                next_number = await session.scalar(
                    select(func.max(EvaluationJudgeAttempt.attempt_number)).where(
                        EvaluationJudgeAttempt.candidate_attempt_id == candidate.id,
                        EvaluationJudgeAttempt.judge_agent_id == source.judge_agent_id,
                        EvaluationJudgeAttempt.model_id == source.model_id,
                    )
                )
                judge = EvaluationJudgeAttempt(
                    id=new_judge_id,
                    candidate_attempt_id=candidate.id,
                    judge_agent_id=source.judge_agent_id,
                    model_id=source.model_id,
                    attempt_number=int(next_number or 0) + 1,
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
                    owner_user_id=owner_user_id,
                    execution_principal=execution_principal,
                    work_items=[{"judge_attempt_id": judge.id}],
                    idempotency_key=job_key,
                    request_fingerprint=fingerprint,
                )
        except ValueError:
            existing_id = await EvaluationRunService._existing_work_item_id(
                owner_user_id=owner_user_id,
                tenant_id=execution_principal.tenant_name,
                idempotency_key=job_key,
                request_fingerprint=fingerprint,
                item_key="judge_attempt_id",
            )
            if existing_id is not None:
                return existing_id
            raise
        except IntegrityError:
            existing_id = await EvaluationRunService._existing_work_item_id(
                owner_user_id=owner_user_id,
                tenant_id=execution_principal.tenant_name,
                idempotency_key=job_key,
                request_fingerprint=fingerprint,
                item_key="judge_attempt_id",
            )
            if existing_id is not None:
                return existing_id
            raise
        return new_judge_id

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
    async def get_work_item_contexts(
        *,
        run_id: str,
        owner_user_id: str,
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
                .where(
                    EvaluationRun.id == run_id,
                    EvaluationRun.owner_user_id == owner_user_id,
                    or_(*conditions),
                )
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
        owner_user_id: str,
        ownership: BatchJobOwnership,
        attempt_id: str,
        attempt_type: Literal["candidate", "judge"],
        conversation_id: str,
    ) -> None:
        """Persist chat identity as soon as execution creates a conversation."""
        if not conversation_id:
            raise ValueError("Evaluation conversation ID is required")
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            await EvaluationRunService._require_processing_claim(session, ownership)
            run: Any = await EvaluationRunService._owned_run(session, run_id=run_id, owner_user_id=owner_user_id)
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
                                    (
                                        successful_root_duration,
                                        ExecutionMetric.duration_ms,
                                    ),
                                    else_=0,
                                )
                            ),
                            0,
                        ).label("root_duration_ms"),
                        func.coalesce(
                            func.sum(
                                case(
                                    (
                                        successful_root_duration,
                                        1,
                                    ),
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
