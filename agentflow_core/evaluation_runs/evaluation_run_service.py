"""Persistence for evaluation runs, candidate attempts, and judge attempts."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal, cast

from sqlalchemy import (
    func,
    or_,
    select,
    text,
    tuple_,
    union,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from agentflow_core.agent_lab.evaluation_dataset_sources import (
    DatasetQuestionSource,
    DatasetSourceChanged,
    read_dataset_question_source,
)
from agentflow_core.batch.job_cancellation import mark_cancelled_in_session
from agentflow_core.batch.job_store import (
    create_job_in_session,
    fail_queued_job_if_generation_in_session,
    find_job_by_idempotency_key,
    mark_failed_in_session,
)
from agentflow_core.catalog.evaluation_config_integrity import resolve_run_agent_configuration
from agentflow_core.database._sqlstate import constraint_name
from agentflow_core.database.connection import get_database, resolved_tenant_name
from agentflow_core.database.job_control.job_claim import BatchJobClaimLost, BatchJobOwnership
from agentflow_core.database.migration_models import (
    EvaluationCandidateAttempt,
    EvaluationJudgeAttempt,
    EvaluationQuestion,
    EvaluationQuestionSet,
    EvaluationQuestionSetItem,
    EvaluationRequestReceipt,
    EvaluationRun,
)
from agentflow_core.evals.datasets import EvaluationQuestionInput
from agentflow_core.evals.environment_registry import eval_environment_registry
from agentflow_core.evals.evaluation_lab import EvaluationLabRunReference
from agentflow_core.evals.judge_contract import JUDGE_SERIALIZATION_VERSION, EvaluationJudgeContract
from agentflow_core.evals.judge_reviews import reserved_sets
from agentflow_core.evals.outcomes import EvaluationCandidateAttemptUpdate, EvaluationJudgeAttemptUpdate
from agentflow_core.evals.persistence_ids import evaluation_fingerprint, new_evaluation_id
from agentflow_core.evals.question_set_persistence import (
    EvaluationQuestionSetInput,
    create_question_set,
    create_question_sets,
    replay_question_set_create,
)
from agentflow_core.evals.question_sets import find_packaged_question_set
from agentflow_core.evals.run_builder import (
    build_candidate_attempts,
    build_judge_attempts,
    build_question_rows,
    build_run_row,
    lock_question_sets,
    missing_question_set_id,
    reject_reused_validation_questions,
    run_request_fingerprint_fields,
    turn_rows,
    validate_run_request,
)
from agentflow_core.evals.run_models import (
    EvaluationAttemptMetrics,
    EvaluationBulkActivity,
    EvaluationBulkKind,
    EvaluationModelConfig,
    EvaluationVerdict,
)
from agentflow_core.evals.run_status import stored_run_status
from agentflow_core.evaluation_runs.reports import (
    failed_candidate_attempts,
    get_attempt_metrics,
    get_reports,
    list_runs,
    rejudge_candidate_attempts,
)
from agentflow_core.evaluation_runs.skill_preview_acceptance import SkillPreviewReplay, accept_preview, preview_plan
from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from agentflow_core.execution.scoped_runtime import capture_runtime_model_policy_overlay
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.job_admission import JobMetadata
from agentflow_core.plugins.budget_context import RunBudget
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


_BULK_TARGETS: dict[EvaluationBulkKind, str] = {
    "rerun_failed": "failed candidate attempts to rerun",
    "rejudge": "completed candidate attempts to re-judge",
}


class EvaluationQuestionSetNotFoundError(LookupError):
    """The requested question set is not owned by the caller."""


class EvaluationQuestionSetConflictError(ValueError):
    """The set no longer matches the version used to prepare an edit."""


def _check_question_split(existing: EvaluationQuestionSet, questions: Sequence[EvaluationQuestionInput]) -> None:
    if existing.questions:
        reserved = existing.questions[0].turns[0].get("review_split") == "holdout"
        if any((q.turns[0].review_split == "holdout") != reserved for q in questions):
            raise EvaluationQuestionSetConflictError("Keep reserved questions separate from development questions.")


def _next_question_set_revision(previous: datetime) -> datetime:
    return max(utc_now_aware(), previous + timedelta(microseconds=1))


class EvaluationRunService:
    """Own evaluation-run persistence without owning agent execution."""

    get_reports = staticmethod(get_reports)
    get_attempt_metrics = staticmethod(get_attempt_metrics)
    list_runs = staticmethod(list_runs)
    _new_id = staticmethod(new_evaluation_id)
    _fingerprint = staticmethod(evaluation_fingerprint)
    create_question_set = staticmethod(create_question_set)
    create_question_sets = staticmethod(create_question_sets)
    replay_question_set_create = staticmethod(replay_question_set_create)

    @staticmethod
    def _principal_snapshot(principal: AuthenticatedPrincipal) -> dict[str, object]:
        return principal.model_dump(
            mode="json",
            exclude_computed_fields=True,
            exclude={"admin_tenant_name", "runtime_budget_context"},
        )

    @staticmethod
    async def get_request_receipt(
        *, caller: AuthenticatedPrincipal, idempotency_key: str, session: AsyncSession | None = None
    ) -> EvaluationRequestReceipt | None:
        # The tenant database is the tenant boundary: a caller from another tenant has no receipts in this one.
        if caller.tenant_name != resolved_tenant_name():
            return None
        async with session_scope(await get_database(), session) as read_session:
            return await read_session.scalar(
                select(EvaluationRequestReceipt).where(
                    EvaluationRequestReceipt.owner_user_id == caller.user_id,
                    EvaluationRequestReceipt.idempotency_key == idempotency_key,
                )
            )

    @staticmethod
    async def cancel_request(
        *, caller: AuthenticatedPrincipal, idempotency_key: str, session: AsyncSession | None = None
    ) -> str | None:
        """Commit cancellation intent before touching the job; late creates cannot publish work."""
        if caller.tenant_name != resolved_tenant_name():  # another tenant's request is not in this database
            return None
        async with write_scope(await get_database(), session) as session:
            return await session.scalar(
                pg_insert(EvaluationRequestReceipt)
                .values(owner_user_id=caller.user_id, idempotency_key=idempotency_key, cancel_requested=True)
                .on_conflict_do_update(
                    index_elements=["owner_user_id", "idempotency_key"],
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
        job = await find_job_by_idempotency_key(user_id=caller.user_id, idempotency_key=idempotency_key)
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
        run_status = run.status
        if run_status in {"queued", "running"}:
            raise ValueError("An evaluation rerun cannot be queued while its run is active")
        if run_status == "cancelled":
            raise ValueError("A cancelled evaluation run is final and cannot be rerun")

    @staticmethod
    async def _refresh_run_status(session: Any, run: EvaluationRun) -> None:
        if run.status in {"cancelled", "failed"}:
            return
        candidate, judge = EvaluationCandidateAttempt, EvaluationJudgeAttempt
        scored = (
            (candidate.status == "completed")
            & (judge.status == "completed")
            & judge.verdict["verdict"].astext.in_(("pass", "fail"))
        )
        attempts = (
            select(scored.is_(True).label("scored"))
            .select_from(candidate)
            .join(EvaluationQuestion, EvaluationQuestion.id == candidate.question_id)
            .outerjoin(judge, judge.candidate_attempt_id == candidate.id)
            .where(EvaluationQuestion.run_id == run.id)
        )
        active = ("pending", "running")
        pending = attempts.where(or_(candidate.status.in_(active), judge.status.in_(active)))
        if await session.scalar(select(pending.exists())):
            run.status = "running"
        else:
            # A rerun supersedes earlier failures only in its own question and candidate slot.
            slot = (candidate.question_id, candidate.candidate_position)
            latest = (
                attempts.distinct(*slot)
                .order_by(*slot, candidate.attempt_number.desc(), judge.attempt_number.desc())
                .subquery()
            )
            run.status = "completed" if await session.scalar(select(func.bool_and(latest.c.scored))) else "failed"
            run.active_job_id = None
        run.updated_at = utc_now_aware()

    @staticmethod
    async def count_questions(*, question_set_ids: Sequence[str], session: AsyncSession | None = None) -> int:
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
        async with session_scope(await get_database(), session) as read_session:
            rows = (
                await read_session.execute(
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
        source_evaluation: JsonObject | None = None,
        source_run_id: str | None = None,
        record_agent_configuration: bool = False,
        agent_configuration: JsonObject | None = None,
        repeat_questions: int = 1,
        session: AsyncSession | None = None,
    ) -> str:
        """Create one run and its complete question-model attempt matrix.

        Candidate and judge calls, including reruns, reserve their maximum cost against
        ``max_cost_usd``. With no run limit the monthly caps still apply.
        """
        skill_preview = preview_plan(agent_configuration)
        validate_run_request(
            question_set_ids=question_set_ids,
            agent_id=agent_id,
            candidates=candidates,
            judge_agent_id=judge_agent_id,
            judge=judge,
            execution_principal=execution_principal,
            max_cost_usd=max_cost_usd,
            snapshot_questions=snapshot_questions,
            repeat_questions=repeat_questions,
            skill_preview=skill_preview,
        )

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

        now = utc_now_aware()
        run_id = EvaluationRunService._new_id("eval")
        job_id = EvaluationRunService._new_id("evaljob")
        job_key = f"evaluation:create:{idempotency_key}"
        fingerprint = EvaluationRunService._fingerprint(
            run_request_fingerprint_fields(
                name=name,
                question_set_ids=question_set_ids,
                agent_id=agent_id,
                candidates=candidates,
                judge_agent_id=judge_agent_id,
                judge=judge,
                max_cost_usd=max_cost_usd,
                repeat_questions=repeat_questions,
                snapshot_questions=snapshot_questions,
                source_evaluation=source_evaluation,
                source_run_id=source_run_id,
                record_agent_configuration=record_agent_configuration,
                agent_configuration=agent_configuration,
            )
        )
        replayed_run_id = await EvaluationRunService._replayed_run_id(
            caller=execution_principal, idempotency_key=idempotency_key, job_key=job_key, fingerprint=fingerprint
        )
        if replayed_run_id is not None:
            return replayed_run_id

        agent_configuration = await resolve_run_agent_configuration(
            agent_id,
            execution_principal.user_id,
            agent_configuration=agent_configuration,
            record_agent_configuration=record_agent_configuration,
            source_evaluation=source_evaluation,
            source_run_id=source_run_id,
        )

        try:
            async with write_scope(await get_database(), session) as write_session:
                if skill_preview is not None:
                    await accept_preview(write_session, run_id=run_id, plan=skill_preview)
                question_sets_by_id = await lock_question_sets(write_session, database_question_set_ids)
                missing_id = missing_question_set_id(
                    question_set_ids,
                    snapshot_questions=snapshot_questions,
                    question_sets_by_id=question_sets_by_id,
                    packaged_question_sets=packaged_question_sets,
                )
                if missing_id is not None:
                    raise EvaluationQuestionSetNotFoundError(missing_id)
                run = build_run_row(
                    run_id=run_id,
                    job_id=job_id,
                    name=name,
                    execution_principal=execution_principal,
                    question_set_ids=question_set_ids,
                    source_evaluation=source_evaluation,
                    agent_configuration=agent_configuration,
                    max_cost_usd=max_cost_usd,
                    repeat_questions=repeat_questions,
                    judge=judge,
                    now=now,
                )
                write_session.add(run)

                question_rows = build_question_rows(
                    run_id=run_id,
                    question_set_ids=question_set_ids,
                    snapshot_questions=snapshot_questions,
                    packaged_question_sets=packaged_question_sets,
                    question_sets_by_id=question_sets_by_id,
                    repeat_questions=repeat_questions,
                    candidate_count=len(candidates),
                    new_id=EvaluationRunService._new_id,
                )
                await reject_reused_validation_questions(
                    write_session,
                    question_rows,
                    agent_configuration=agent_configuration,
                    source_evaluation=source_evaluation,
                )
                write_session.add_all(question_rows)
                await write_session.flush()

                candidate_rows = build_candidate_attempts(
                    question_rows,
                    agent_id=agent_id,
                    candidates=candidates,
                    now=now,
                    new_id=EvaluationRunService._new_id,
                )
                write_session.add_all(candidate_rows)
                await write_session.flush()
                judge_rows = build_judge_attempts(
                    candidate_rows,
                    judge_agent_id=judge_agent_id,
                    judge=judge,
                    now=now,
                    new_id=EvaluationRunService._new_id,
                )
                write_session.add_all(judge_rows)
                await EvaluationRunService._enqueue_work(
                    write_session,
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
            replayed_run_id = await EvaluationRunService._replayed_run_id(
                caller=execution_principal,
                idempotency_key=idempotency_key,
                job_key=job_key,
                fingerprint=fingerprint,
                cause=exc,
            )
            if replayed_run_id is None or session is not None:
                raise
            return replayed_run_id

        return run_id

    @staticmethod
    async def _replayed_run_id(
        *,
        caller: AuthenticatedPrincipal,
        idempotency_key: str,
        job_key: str,
        fingerprint: str,
        cause: BaseException | None = None,
    ) -> str | None:
        """The run an identical earlier request created: its receipt, else its still-recorded create job."""
        retained_run_id = await EvaluationRunService.find_run_by_request_key(
            caller=caller, idempotency_key=idempotency_key, request_fingerprint=fingerprint
        )
        if retained_run_id is not None:
            return retained_run_id
        existing = await EvaluationRunService._existing_job_config(
            caller=caller,
            idempotency_key=job_key,
            request_fingerprint=fingerprint,
        )
        if existing is None:
            return None
        existing_run_id = existing["run_id"]
        if not isinstance(existing_run_id, str) or not existing_run_id:
            error = RuntimeError("Existing evaluation job is missing its run ID")
            if cause is None:
                raise error
            raise error from cause
        return existing_run_id

    @staticmethod
    async def get_question_set(
        *, question_set_id: str, session: AsyncSession | None = None
    ) -> EvaluationQuestionSet | None:
        async with session_scope(await get_database(), session) as read_session:
            return await read_session.scalar(
                select(EvaluationQuestionSet)
                .where(EvaluationQuestionSet.id == question_set_id)
                .options(selectinload(EvaluationQuestionSet.questions))
            )

    @staticmethod
    async def list_question_sets(
        *, limit: int, after: tuple[datetime, str] | None = None, session: AsyncSession | None = None
    ) -> tuple[list[EvaluationQuestionSet], int]:
        statement = select(EvaluationQuestionSet).options(selectinload(EvaluationQuestionSet.questions))
        if after is not None:
            statement = statement.where(tuple_(EvaluationQuestionSet.updated_at, EvaluationQuestionSet.id) < after)
        statement = statement.order_by(EvaluationQuestionSet.updated_at.desc(), EvaluationQuestionSet.id.desc()).limit(
            limit
        )
        async with session_scope(await get_database(), session) as read_session:
            total = int(await read_session.scalar(select(func.count()).select_from(EvaluationQuestionSet)) or 0)
            return list(await read_session.scalars(statement)), total

    @staticmethod
    async def page_question_sets(
        *, limit: int, after: tuple[datetime, str] | None = None, session: AsyncSession | None = None
    ) -> list[EvaluationQuestionSet]:
        statement = select(EvaluationQuestionSet).options(selectinload(EvaluationQuestionSet.questions))
        if after is not None:
            statement = statement.where(tuple_(EvaluationQuestionSet.created_at, EvaluationQuestionSet.id) < after)
        statement = statement.order_by(EvaluationQuestionSet.created_at.desc(), EvaluationQuestionSet.id.desc()).limit(
            limit
        )
        async with session_scope(await get_database(), session) as read_session:
            return list(await read_session.scalars(statement))

    @staticmethod
    async def replace_question_set(
        *,
        question_set_id: str,
        question_set: EvaluationQuestionSetInput,
        expected_updated_at: datetime | None = None,
        session: AsyncSession | None = None,
    ) -> EvaluationQuestionSet | None:
        """Replace a set's editable content without changing existing run snapshots."""
        if not question_set.name or not question_set.questions:
            raise ValueError("Evaluation question set must contain a name and at least one question")

        async with write_scope(await get_database(), session) as session:
            existing = await session.scalar(
                select(EvaluationQuestionSet)
                .where(EvaluationQuestionSet.id == question_set_id)
                .options(selectinload(EvaluationQuestionSet.questions))
                .with_for_update()
            )
            if existing is None:
                return None
            revision = existing.updated_at
            _check_question_split(existing, question_set.questions)
            if expected_updated_at is not None and revision != expected_updated_at:
                raise EvaluationQuestionSetConflictError("The question set changed. Reload it before saving.")

            def policy_key(item: EvaluationQuestionInput | EvaluationQuestionSetItem) -> tuple[str, str]:
                if item.scenario_id is not None:
                    return "scenario", item.scenario_id
                if isinstance(item, EvaluationQuestionInput):
                    turns = turn_rows(item.turns)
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

            # A request without the field keeps policy by scenario identity or unchanged content, never position.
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
                    turns=turn_rows(item.turns),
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
        session: AsyncSession | None = None,
    ) -> EvaluationQuestionSet | None:
        """Write one item under the same parent lock used by whole-set replacement."""
        async with write_scope(await get_database(), session) as session:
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
                source_mode = prepared.tool_effects_mode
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
            revision = existing.updated_at
            if revision != expected_updated_at:
                raise EvaluationQuestionSetConflictError("The question set changed. Reload it before saving.")

            _check_question_split(existing, [question])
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
            item.turns = turn_rows(question.turns)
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
    async def delete_question_set(*, question_set_id: str, session: AsyncSession | None = None) -> bool:
        """Delete a question set while preserving any run snapshots."""
        async with write_scope(await get_database(), session) as session:
            existing = await session.scalar(
                select(EvaluationQuestionSet).where(EvaluationQuestionSet.id == question_set_id).with_for_update()
            )
            if existing is None:
                return False
            await session.delete(existing)
        return True

    @staticmethod
    async def start_candidate_attempt(
        *, run_id: str, ownership: BatchJobOwnership, attempt_id: str, session: AsyncSession | None = None
    ) -> bool:
        now = utc_now_aware()
        async with write_scope(await get_database(), session) as session:
            await EvaluationRunService._require_processing_claim(session, ownership)
            run = await EvaluationRunService._locked_run(session, run_id=run_id)
            if run.active_job_id != ownership.job_id or run.status in {"cancelled", "failed", "completed"}:
                return False
            attempt = await EvaluationRunService._owned_candidate(session, run_id=run_id, attempt_id=attempt_id)
            attempt_status = attempt.status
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
        *,
        run_id: str,
        ownership: BatchJobOwnership,
        outcome: EvaluationCandidateAttemptUpdate,
        session: AsyncSession | None = None,
    ) -> None:
        now = utc_now_aware()
        async with write_scope(await get_database(), session) as session:
            await EvaluationRunService._require_processing_claim(session, ownership)
            run = await EvaluationRunService._locked_run(session, run_id=run_id)
            if run.active_job_id != ownership.job_id:
                raise ValueError("Evaluation worker no longer owns the active run")
            attempt = await EvaluationRunService._owned_candidate(
                session,
                run_id=run_id,
                attempt_id=outcome.attempt_id,
            )
            if attempt.status != "running":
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
        session: AsyncSession | None = None,
    ) -> bool:
        now = utc_now_aware()
        async with write_scope(await get_database(), session) as session:
            await EvaluationRunService._require_processing_claim(session, ownership)
            run = await EvaluationRunService._locked_run(session, run_id=run_id)
            if run.active_job_id != ownership.job_id or run.status in {"cancelled", "failed", "completed"}:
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
            if candidate.status != "completed" or not candidate.conversation_id:
                raise ValueError("Judge attempts require a completed candidate conversation")
            judge_status = judge.status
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
        *,
        run_id: str,
        ownership: BatchJobOwnership,
        outcome: EvaluationJudgeAttemptUpdate,
        session: AsyncSession | None = None,
    ) -> None:
        method = outcome.verdict.get("method") if outcome.verdict else None
        deterministic = method in {"tool_requirements", "verdict_match"}
        if outcome.status == "completed":
            if outcome.verdict is None or not outcome.turn_verdicts:
                raise ValueError("Completed judge attempts require a verdict and turn evidence")
            if method == "verdict_match":
                if (
                    outcome.conversation_id is not None
                    or len(outcome.turn_verdicts) != 1
                    or outcome.turn_verdicts[0]["verdict"] != outcome.verdict["verdict"]
                ):
                    raise ValueError("A verdict match requires one consistent deterministic score")
            elif deterministic:
                if (
                    outcome.conversation_id is not None
                    or outcome.verdict["verdict"] != "fail"
                    or any(turn["verdict"] != "fail" for turn in outcome.turn_verdicts)
                ):
                    raise ValueError("Tool-requirement scores must fail without a judge conversation")
            elif outcome.conversation_id is None:
                raise ValueError("Completed model judges require a conversation")
        if outcome.status != "completed" and (outcome.verdict is not None or outcome.turn_verdicts is not None):
            raise ValueError("Non-completed judge attempts cannot have a verdict")
        now = utc_now_aware()
        async with write_scope(await get_database(), session) as session:
            await EvaluationRunService._require_processing_claim(session, ownership)
            run = await EvaluationRunService._locked_run(session, run_id=run_id)
            if run.active_job_id != ownership.job_id:
                raise ValueError("Evaluation worker no longer owns the active run")
            judge = await EvaluationRunService._owned_judge(
                session,
                run_id=run_id,
                judge_attempt_id=outcome.judge_attempt_id,
            )
            if judge.status != "running":
                raise ValueError(f"Evaluation judge attempt '{outcome.judge_attempt_id}' is not running")
            contract = cast(dict[str, Any] | None, judge.judge_contract)
            if deterministic and (contract is None or contract["serialization_version"] != JUDGE_SERIALIZATION_VERSION):
                raise ValueError("Deterministic scores require the current versioned scoring contract")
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
        session: AsyncSession | None = None,
    ) -> bool:
        if (ownership is None) == (failed_claim_generation is None):
            raise ValueError("Evaluation run failure requires one exact batch-job claim")
        if ownership is not None and ownership.job_id != job_id:
            raise ValueError("Evaluation run failure job ID does not match its processing claim")
        if failed_claim_generation is not None and (
            type(failed_claim_generation) is not int or failed_claim_generation < 0
        ):
            raise ValueError("Failed evaluation claim generation must be a non-negative integer")
        now = utc_now_aware()
        async with write_scope(await get_database(), session) as session:
            if ownership is not None:
                if not await mark_failed_in_session(session, ownership, error):
                    raise BatchJobClaimLost(f"Evaluation worker no longer owns batch job {job_id!r}")
                job_was_already_failed = False
            elif failed_claim_generation is not None:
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
            else:  # Unreachable: the guard above requires exactly one claim.
                raise ValueError("Evaluation run failure requires one exact batch-job claim")
            run = await EvaluationRunService._locked_run(session, run_id=run_id)
            run_status = run.status
            active_job_id = run.active_job_id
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
    async def cancel_run(*, run_id: str, session: AsyncSession | None = None) -> list[str]:
        """Stop a queued or running run; return the conversations of its attempts still in flight.

        Every attempt not yet started becomes ``not_run`` and the run is ``cancelled`` at once. A job a worker
        has claimed stays with that worker, which records its in-flight attempts after their chats are
        cancelled and then closes the job (``close_cancelled_run``). An unclaimed job is closed here; any
        attempt an earlier worker left ``running`` may have reached its provider and becomes ``unknown``.
        Cancelling a cancelled run changes nothing and returns its in-flight conversations again, so a retry
        re-delivers their cancellation. A completed or failed run cannot be cancelled.
        """
        now = utc_now_aware()
        async with write_scope(await get_database(), session) as session:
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
            if run.active_job_id != job_id:
                raise ValueError(f"Evaluation run '{run_id}' changed while it was being cancelled; retry")
            run_status = run.status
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
            conversation_ids = sorted(cid for cid in (await session.scalars(in_flight)).all() if cid is not None)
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
            if job_status == "queued" and job_id is not None:
                await EvaluationRunService._close_cancelled_job(session, run=run, job_id=job_id, now=now)
            run.status = "cancelled"
            run.updated_at = now
            return conversation_ids

    @staticmethod
    async def close_cancelled_run(
        *, run_id: str, ownership: BatchJobOwnership, session: AsyncSession | None = None
    ) -> bool:
        """Close the worker's job when its run was cancelled; return whether it was.

        The worker calls this once it has stopped claiming work and none of its own attempts is in flight, so an
        attempt still ``running`` was left by an earlier worker whose provider call may have been sent.
        """
        now = utc_now_aware()
        async with write_scope(await get_database(), session) as session:
            await EvaluationRunService._require_processing_claim(session, ownership)
            run = await EvaluationRunService._locked_run(session, run_id=run_id)
            # A run that completed has already released its job.
            if run.status != "cancelled" or run.active_job_id != ownership.job_id:
                return False
            await EvaluationRunService._close_cancelled_job(session, run=run, job_id=ownership.job_id, now=now)
            run.updated_at = now
            return True

    @staticmethod
    async def _close_cancelled_job(session: Any, *, run: EvaluationRun, job_id: str, now: datetime) -> None:
        await EvaluationRunService._transition_run_attempts(
            session,
            run_id=run.id,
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
        session: AsyncSession | None = None,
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

        now = utc_now_aware()
        new_attempt_id = EvaluationRunService._new_id("attempt")
        job_id = EvaluationRunService._new_id("evaljob")
        try:
            async with write_scope(await get_database(), session) as write_session:
                run = await EvaluationRunService._locked_run(write_session, run_id=run_id)
                EvaluationRunService._require_rerunnable(run)
                source = await EvaluationRunService._owned_candidate(
                    write_session,
                    run_id=run_id,
                    attempt_id=source_attempt_id,
                )
                if source.status in {"pending", "running"}:
                    raise ValueError("A candidate can only be rerun after its current attempt is terminal")
                judge_template = await write_session.scalar(
                    select(EvaluationJudgeAttempt)
                    .where(EvaluationJudgeAttempt.candidate_attempt_id == source.id)
                    .order_by(EvaluationJudgeAttempt.attempt_number.desc())
                    .limit(1)
                )
                if judge_template is None:
                    raise ValueError("Evaluation candidate has no judge configuration")
                if judge_template.status in {"pending", "running"}:
                    raise ValueError("A candidate can only be rerun after its judge attempt is terminal")
                next_number = await write_session.scalar(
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
                write_session.add(attempt)
                await write_session.flush()
                write_session.add(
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
                    write_session,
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
            if existing_id is not None and session is None:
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
        session: AsyncSession | None = None,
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

        now = utc_now_aware()
        job_id = EvaluationRunService._new_id("evaljob")
        try:
            async with write_scope(await get_database(), session) as write_session:
                run = await EvaluationRunService._locked_run(write_session, run_id=run_id)
                EvaluationRunService._require_rerunnable(run)
                question = await write_session.scalar(
                    select(EvaluationQuestion)
                    .where(EvaluationQuestion.id == question_id, EvaluationQuestion.run_id == run_id)
                    .with_for_update()
                )
                if question is None:
                    raise ValueError(f"Evaluation question '{question_id}' was not found in run '{run_id}'")

                sources = list(
                    await write_session.scalars(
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
                    source.status in {"pending", "running"}
                    or any(judge.status in {"pending", "running"} for judge in source.judge_attempts)
                    for source in sources
                ):
                    raise ValueError("A question can only be rerun after its original candidate attempts are terminal")
                if any(not source.judge_attempts for source in sources):
                    raise ValueError("Evaluation candidate has no judge configuration")

                max_attempt_numbers = dict(
                    (
                        await write_session.execute(
                            select(
                                EvaluationCandidateAttempt.candidate_position,
                                func.max(EvaluationCandidateAttempt.attempt_number),
                            )
                            .where(EvaluationCandidateAttempt.question_id == question_id)
                            .group_by(EvaluationCandidateAttempt.candidate_position)
                        )
                    )
                    .tuples()
                    .all()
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
                    write_session.add(attempt)
                    write_session.add(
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
                    write_session,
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
            if existing is not None and session is None:
                return
            raise

    @staticmethod
    async def rerun_judge_attempt(
        *,
        run_id: str,
        source_judge_attempt_id: str,
        execution_principal: AuthenticatedPrincipal,
        idempotency_key: str,
        session: AsyncSession | None = None,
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

        now = utc_now_aware()
        new_judge_id = EvaluationRunService._new_id("judge")
        job_id = EvaluationRunService._new_id("evaljob")
        try:
            async with write_scope(await get_database(), session) as write_session:
                run = await EvaluationRunService._locked_run(write_session, run_id=run_id)
                EvaluationRunService._require_rerunnable(run)
                source = await EvaluationRunService._owned_judge(
                    write_session,
                    run_id=run_id,
                    judge_attempt_id=source_judge_attempt_id,
                )
                if source.status in {"pending", "running"}:
                    raise ValueError("A judge can only be rerun after its current attempt is terminal")
                candidate = await EvaluationRunService._owned_candidate(
                    write_session,
                    run_id=run_id,
                    attempt_id=source.candidate_attempt_id,
                )
                if candidate.status != "completed" or not candidate.conversation_id:
                    raise ValueError("Judge reruns require a completed candidate conversation")
                # Numbered across every judge of the candidate, whatever its model, so the newest sorts last.
                next_number = await write_session.scalar(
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
                    attempt_number=int(next_number or 0) + 1,
                    status="pending",
                    created_at=now,
                    updated_at=now,
                )
                write_session.add(judge)
                run.status = "queued"
                run.active_job_id = job_id
                run.updated_at = now
                await EvaluationRunService._enqueue_work(
                    write_session,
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
            if existing_id is not None and session is None:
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
        session: AsyncSession | None = None,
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
        async with session_scope(database, session) as read_session:
            targets = select_targets(await EvaluationRunService._run_questions(read_session, run_id=run_id))
        if not targets:
            raise ValueError(f"Evaluation run '{run_id}' has no {_BULK_TARGETS[kind]}")
        await admit(targets)

        now = utc_now_aware()
        job_id = EvaluationRunService._new_id("evaljob")
        try:
            async with write_scope(database, session) as write_session:
                run = await EvaluationRunService._locked_run(write_session, run_id=run_id)
                EvaluationRunService._require_rerunnable(run)
                targets = select_targets(await EvaluationRunService._run_questions(write_session, run_id=run_id))
                if not targets:
                    raise ValueError(f"Evaluation run '{run_id}' has no {_BULK_TARGETS[kind]}")
                new_judges = plan(run, targets, now)
                write_session.add_all(new_judges)
                run.status = "queued"
                run.active_job_id = job_id
                run.updated_at = now
                await write_session.flush()
                work_items = (
                    [{"candidate_attempt_id": cast(str, judge.candidate_attempt.id)} for judge in new_judges]
                    if kind == "rerun_failed"
                    else [{"judge_attempt_id": judge.id} for judge in new_judges]
                )
                await EvaluationRunService._enqueue_work(
                    write_session,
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
            if existing is not None and session is None:
                return existing["result_ids"]
            raise
        return [next(iter(item.values())) for item in work_items]

    @staticmethod
    async def rerun_failed(
        *,
        run_id: str,
        include_unknown: bool,
        errors_only: bool = False,
        admit: Callable[[list[EvaluationCandidateAttempt]], Awaitable[None]],
        execution_principal: AuthenticatedPrincipal,
        idempotency_key: str,
    ) -> list[str]:
        """Retry failed executions and optionally unknowns. Include wrong answers unless errors_only is set."""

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
            request={"include_unknown": include_unknown, "errors_only": errors_only},
            execution_principal=execution_principal,
            idempotency_key=idempotency_key,
            select_targets=lambda questions: failed_candidate_attempts(
                questions, include_unknown=include_unknown, errors_only=errors_only
            ),
            admit=admit,
            plan=plan,
        )

    @staticmethod
    async def rejudge(
        *,
        run_id: str,
        judge: EvaluationModelConfig,
        only_verdict: EvaluationVerdict | None,
        errors_only: bool = False,
        admit: Callable[[list[EvaluationCandidateAttempt]], Awaitable[None]],
        execution_principal: AuthenticatedPrincipal,
        idempotency_key: str,
    ) -> list[str]:
        """Rescore selected answers without changing the run’s judge. Use errors_only to preserve existing verdicts."""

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
                "errors_only": errors_only,
            },
            execution_principal=execution_principal,
            idempotency_key=idempotency_key,
            select_targets=lambda questions: rejudge_candidate_attempts(
                questions, only_verdict=only_verdict, errors_only=errors_only
            ),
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
        metrics = await EvaluationRunService.get_attempt_metrics(run.id)

        def exact(attempt_id: str) -> Decimal | None:
            cost = metrics[attempt_id].cost
            return Decimal(str(cost.value)) if cost.status == "available" and cost.value is not None else None

        samples: list[Decimal] = []
        for question in run.questions:
            for attempt in question.candidate_attempts:
                judged = [
                    cost
                    for judge in attempt.judge_attempts
                    if judge.status == "completed" and (cost := exact(judge.id)) is not None
                ]
                if kind == "rejudge":
                    samples.extend(judged)
                elif attempt.status == "completed" and judged and (cost := exact(attempt.id)) is not None:
                    samples.append(cost + judged[0])
        if not samples:
            return None
        return sum(samples, Decimal(0)) / len(samples) * count

    @staticmethod
    async def get_run_details(
        run: EvaluationRun, *, session: AsyncSession | None = None
    ) -> tuple[dict[str, EvaluationAttemptMetrics], EvaluationBulkActivity | None, bool, list[str]]:
        async with session_scope(await get_database(), session) as scoped:
            metrics = await get_attempt_metrics(run.id, session=scoped)
            activity = await EvaluationRunService.get_bulk_activity(run, session=scoped)
            is_holdout = bool(run.questions) and (
                any(q.turns[0].get("review_split") == "holdout" for q in run.questions)
                or not set(run.question_set_ids).isdisjoint(await reserved_sets(session=scoped))
            )
            holdout_ids: list[str] = []
            if run.status == "completed" and not is_holdout and run.question_set_ids:
                links = await scoped.scalars(
                    select(EvaluationQuestionSet.holdout_set_id)
                    .where(EvaluationQuestionSet.id.in_(run.question_set_ids))
                    .order_by(EvaluationQuestionSet.id)
                )
                holdout_ids = [link for link in links if link is not None]
        return metrics, activity, is_holdout, holdout_ids

    @staticmethod
    async def get_bulk_activity(
        run: EvaluationRun, *, session: AsyncSession | None = None
    ) -> EvaluationBulkActivity | None:
        """The progress of the bulk job the run is processing; ``None`` when its active job, if any, is not bulk."""
        if run.active_job_id is None:
            return None
        async with session_scope(await get_database(), session) as read_session:
            job = (
                await read_session.execute(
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
    async def get_run(*, run_id: str, session: AsyncSession | None = None) -> EvaluationRun | None:
        async with session_scope(await get_database(), session) as read_session:
            return await read_session.scalar(
                select(EvaluationRun)
                .where(EvaluationRun.id == run_id)
                .options(
                    selectinload(EvaluationRun.questions)
                    .selectinload(EvaluationQuestion.candidate_attempts)
                    .selectinload(EvaluationCandidateAttempt.judge_attempts)
                )
            )

    @staticmethod
    async def run_cancelled(*, run_id: str, session: AsyncSession | None = None) -> bool:
        """Whether the run was cancelled, so its worker must stop claiming work."""
        async with session_scope(await get_database(), session) as read_session:
            status = await read_session.scalar(select(EvaluationRun.status).where(EvaluationRun.id == run_id))
        return status == "cancelled"

    @staticmethod
    async def get_run_budget(*, run_id: str, session: AsyncSession | None = None) -> RunBudget | None:
        """The spend at which this run stops making candidate calls, if it has a cap."""
        async with session_scope(await get_database(), session) as read_session:
            row = (
                await read_session.execute(select(EvaluationRun.max_cost_usd).where(EvaluationRun.id == run_id))
            ).one()
        return RunBudget(run_id=run_id, cap_usd=row.max_cost_usd) if row.max_cost_usd is not None else None

    @staticmethod
    async def list_lab_evaluations(
        *, session_id: str, session: AsyncSession | None = None
    ) -> list[EvaluationLabRunReference]:
        """Latest run per scope, draft group and validation question-set selection."""
        context = EvaluationRun.source_evaluation
        scope = context["scope"].astext
        candidate_ids = context["candidate_ids"]
        validation_ids = context["validation_question_set_ids"]
        async with session_scope(await get_database(), session) as read_session:
            rows = (
                await read_session.execute(
                    select(EvaluationRun.id, EvaluationRun.status, context, EvaluationRun.created_at)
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
                status=stored_run_status(row.status),
                scope=row.source_evaluation["scope"],
                candidate_ids=row.source_evaluation["candidate_ids"],
                validation_question_set_ids=row.source_evaluation.get("validation_question_set_ids"),
                source_config_fingerprint=row.source_evaluation.get("source_config_fingerprint"),
            )
            for row in sorted(rows, key=lambda row: (row.created_at, row.id))
        ]

    @staticmethod
    async def get_agent_configuration(*, run_id: str, session: AsyncSession | None = None) -> JsonObject | None:
        """Read a server-owned configuration snapshot without exposing its definition to clients."""
        async with session_scope(await get_database(), session) as read_session:
            return await read_session.scalar(
                select(EvaluationRun.agent_configuration).where(EvaluationRun.id == run_id)
            )

    @staticmethod
    async def get_dispatch_configuration(
        *, run_id: str, session: AsyncSession | None = None
    ) -> tuple[JsonObject | None, JsonObject | None, str]:
        """Read both execution guards and the owner whose prompt settings they were captured with, in one round trip
        and without loading the attempt matrix."""
        async with session_scope(await get_database(), session) as read_session:
            columns = (EvaluationRun.source_evaluation, EvaluationRun.agent_configuration, EvaluationRun.owner_user_id)
            row = (await read_session.execute(select(*columns).where(EvaluationRun.id == run_id))).one()
            return row.source_evaluation, row.agent_configuration, row.owner_user_id

    @staticmethod
    async def get_judge_request_overrides(*, run_id: str, session: AsyncSession | None = None) -> JsonObject | None:
        """Load the frozen judge settings once per claimed work batch."""
        async with session_scope(await get_database(), session) as read_session:
            result = await read_session.execute(
                select(EvaluationRun.judge_request_overrides).where(EvaluationRun.id == run_id)
            )
            return result.scalar_one()

    @staticmethod
    async def get_work_item_contexts(
        *,
        run_id: str,
        candidate_attempt_ids: Sequence[str],
        judge_attempt_ids: Sequence[str],
        session: AsyncSession | None = None,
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

        async with session_scope(await get_database(), session) as read_session:
            result = await read_session.execute(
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
        session: AsyncSession | None = None,
    ) -> bool:
        """Persist chat identity as soon as execution creates a conversation.

        Returns ``False`` when the run has been cancelled, so the caller stops the chat it just started.
        """
        if not conversation_id:
            raise ValueError("Evaluation conversation ID is required")
        async with write_scope(await get_database(), session) as session:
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
            attempt.updated_at = utc_now_aware()
            return run.status != "cancelled"
