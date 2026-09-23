"""PostgreSQL coverage for durable evaluation jobs and attempt reruns."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
from sqlalchemy import delete, text

from framework.batch import job_store
from framework.batch.job_store import (
    BatchJobClaimLost,
    mark_completed,
    mark_processing,
    recover_stale_async_jobs,
    save_results,
)
from framework.database.connection import parse_database_url
from framework.database.migration_models import Conversation, ConversationRun, ExecutionMetric
from framework.database.postgresql import PostgreSQLDatabase
from framework.services import evaluation_run_service
from framework.services.evaluation_run_service import (
    EvaluationCandidateAttemptUpdate,
    EvaluationJudgeAttemptUpdate,
    EvaluationQuestionInput,
    EvaluationQuestionSetInput,
    EvaluationRunService,
)
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


async def test_evaluation_run_queues_matrix_and_reruns_single_attempts(monkeypatch) -> None:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()

    async def get_test_database() -> PostgreSQLDatabase:
        return database

    monkeypatch.setattr(evaluation_run_service, "get_database", get_test_database)
    monkeypatch.setattr(job_store, "get_database", get_test_database)
    owner_user_id = canonical_test_user_id(f"eval-run-{uuid4().hex}")
    principal = authenticated_principal_fixture(user_id=owner_user_id, tenant_name=f"eval-test-{uuid4().hex}")
    run_id: str | None = None
    cancellation_run_id: str | None = None
    question_set_id: str | None = None
    job_ids: set[str] = set()
    conversation_ids: list[str] = []

    try:
        question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=owner_user_id,
            question_set=EvaluationQuestionSetInput(
                name="Evaluation run questions",
                questions=[
                    EvaluationQuestionInput(question="What changed?", expected_answer="The release changed."),
                    EvaluationQuestionInput(question="What is next?", expected_answer="Review the new flow."),
                ],
            ),
        )
        create_args = {
            "owner_user_id": owner_user_id,
            "question_set_ids": [question_set_id],
            "agent_id": "agent-a",
            "model_ids": ["openai/gpt-5.4-mini", "openai/gpt-5.4"],
            "judge_agent_id": "judge-agent",
            "judge_model_id": "openai/gpt-5.4-mini",
            "execution_principal": principal,
            "idempotency_key": "create-once",
        }
        run_id = await EvaluationRunService.create_run(**create_args)
        assert await EvaluationRunService.create_run(**create_args) == run_id
        run = await EvaluationRunService.get_run(run_id=run_id, owner_user_id=owner_user_id)

        assert run is not None
        assert run.status == "queued"
        assert [question.question for question in run.questions] == ["What changed?", "What is next?"]
        assert [[attempt.model_id for attempt in question.candidate_attempts] for question in run.questions] == [
            ["openai/gpt-5.4-mini", "openai/gpt-5.4"],
            ["openai/gpt-5.4-mini", "openai/gpt-5.4"],
        ]
        assert all(
            attempt.status == "pending"
            and len(attempt.judge_attempts) == 1
            and attempt.judge_attempts[0].status == "pending"
            for question in run.questions
            for attempt in question.candidate_attempts
        )
        initial_job_id = run.active_job_id
        assert initial_job_id
        job_ids.add(initial_job_id)
        async with database.async_session_factory() as session:
            job = (
                await session.execute(
                    text("SELECT status, metadata FROM batch_jobs WHERE id = :job_id"),
                    {"job_id": initial_job_id},
                )
            ).one()
            item_count = await session.scalar(
                text("SELECT count(*) FROM batch_job_items WHERE job_id = :job_id"),
                {"job_id": initial_job_id},
            )
        assert job.status == "queued"
        assert job.metadata["operation"] == "evaluation_run"
        assert job.metadata["config"]["run_id"] == run_id
        assert item_count == 4
        ownership = await mark_processing(initial_job_id)
        assert ownership is not None

        first_question_attempts = run.questions[0].candidate_attempts
        successful_candidate, rerun_source = first_question_attempts
        candidate_contexts, judge_contexts = await EvaluationRunService.get_work_item_contexts(
            run_id=run_id,
            owner_user_id=owner_user_id,
            candidate_attempt_ids=[successful_candidate.id],
            judge_attempt_ids=[successful_candidate.judge_attempts[0].id],
        )
        assert candidate_contexts[successful_candidate.id][1].id == successful_candidate.id
        assert (
            judge_contexts[successful_candidate.judge_attempts[0].id][2].id == successful_candidate.judge_attempts[0].id
        )
        candidate_conversation_id = f"conv_{uuid4().hex[:12]}"
        judge_conversation_id = f"conv_{uuid4().hex[:12]}"
        conversation_ids.extend((candidate_conversation_id, judge_conversation_id))
        async with database.async_session_factory() as session, session.begin():
            session.add_all(
                [
                    Conversation(
                        id=candidate_conversation_id,
                        owner_user_id=owner_user_id,
                        title="Candidate",
                        extra_metadata={},
                        origin_type="experiment",
                        origin_id=successful_candidate.id,
                    ),
                    Conversation(
                        id=judge_conversation_id,
                        owner_user_id=owner_user_id,
                        title="Judge",
                        extra_metadata={},
                        origin_type="experiment",
                        origin_id=successful_candidate.judge_attempts[0].id,
                    ),
                ]
            )

        assert await EvaluationRunService.start_candidate_attempt(
            run_id=run_id,
            owner_user_id=owner_user_id,
            ownership=ownership,
            attempt_id=successful_candidate.id,
        )
        await EvaluationRunService.record_attempt_conversation_id(
            run_id=run_id,
            owner_user_id=owner_user_id,
            ownership=ownership,
            attempt_id=successful_candidate.id,
            attempt_type="candidate",
            conversation_id=candidate_conversation_id,
        )
        await EvaluationRunService.record_candidate_attempt(
            run_id=run_id,
            owner_user_id=owner_user_id,
            ownership=ownership,
            outcome=EvaluationCandidateAttemptUpdate(
                attempt_id=successful_candidate.id,
                status="completed",
                conversation_id=candidate_conversation_id,
            ),
        )
        assert await EvaluationRunService.start_judge_attempt(
            run_id=run_id,
            owner_user_id=owner_user_id,
            ownership=ownership,
            judge_attempt_id=successful_candidate.judge_attempts[0].id,
        )
        await EvaluationRunService.record_attempt_conversation_id(
            run_id=run_id,
            owner_user_id=owner_user_id,
            ownership=ownership,
            attempt_id=successful_candidate.judge_attempts[0].id,
            attempt_type="judge",
            conversation_id=judge_conversation_id,
        )
        await EvaluationRunService.record_judge_attempt(
            run_id=run_id,
            owner_user_id=owner_user_id,
            ownership=ownership,
            outcome=EvaluationJudgeAttemptUpdate(
                judge_attempt_id=successful_candidate.judge_attempts[0].id,
                status="completed",
                conversation_id=judge_conversation_id,
                verdict={"verdict": "pass", "reason": "The expected behavior was observed."},
            ),
        )

        assert await EvaluationRunService.start_candidate_attempt(
            run_id=run_id,
            owner_user_id=owner_user_id,
            ownership=ownership,
            attempt_id=rerun_source.id,
        )
        async with database.async_session_factory() as session, session.begin():
            await session.execute(
                text("UPDATE batch_jobs SET lease_expires_at = now() - interval '1 second' WHERE id = :job_id"),
                {"job_id": initial_job_id},
            )
        assert await recover_stale_async_jobs(tenant_id=principal.tenant_name) == 1
        recovered_ownership = await mark_processing(initial_job_id)
        assert recovered_ownership is not None
        assert recovered_ownership.generation > ownership.generation
        assert not await EvaluationRunService.start_candidate_attempt(
            run_id=run_id,
            owner_user_id=owner_user_id,
            ownership=recovered_ownership,
            attempt_id=rerun_source.id,
        )
        with pytest.raises(BatchJobClaimLost):
            await EvaluationRunService.record_candidate_attempt(
                run_id=run_id,
                owner_user_id=owner_user_id,
                ownership=ownership,
                outcome=EvaluationCandidateAttemptUpdate(attempt_id=rerun_source.id, status="failed"),
            )
        ownership = recovered_ownership
        recovered_run = await EvaluationRunService.get_run(run_id=run_id, owner_user_id=owner_user_id)
        assert recovered_run is not None
        assert recovered_run.questions[0].candidate_attempts[1].status == "unknown"
        assert recovered_run.questions[0].candidate_attempts[1].judge_attempts[0].status == "not_run"
        for pending_candidate in recovered_run.questions[1].candidate_attempts:
            assert await EvaluationRunService.start_candidate_attempt(
                run_id=run_id,
                owner_user_id=owner_user_id,
                ownership=ownership,
                attempt_id=pending_candidate.id,
            )
            await EvaluationRunService.record_candidate_attempt(
                run_id=run_id,
                owner_user_id=owner_user_id,
                ownership=ownership,
                outcome=EvaluationCandidateAttemptUpdate(attempt_id=pending_candidate.id, status="failed"),
            )
        completed_run = await EvaluationRunService.get_run(run_id=run_id, owner_user_id=owner_user_id)
        assert completed_run is not None and completed_run.status == "completed"
        assert completed_run.questions[0].candidate_attempts[1].judge_attempts[0].status == "not_run"
        await save_results(
            ownership,
            [{"index": index, "success": True, "result": None, "error": None} for index in range(4)],
        )
        assert await mark_completed(ownership)

        candidate_rerun_args = {
            "run_id": run_id,
            "owner_user_id": owner_user_id,
            "source_attempt_id": rerun_source.id,
            "execution_principal": principal,
            "idempotency_key": "candidate-rerun-once",
        }
        rerun_attempt_id = await EvaluationRunService.rerun_candidate_attempt(**candidate_rerun_args)
        assert await EvaluationRunService.rerun_candidate_attempt(**candidate_rerun_args) == rerun_attempt_id
        rerun_run = await EvaluationRunService.get_run(run_id=run_id, owner_user_id=owner_user_id)
        assert rerun_run is not None and rerun_run.status == "queued"
        job_ids.add(rerun_run.active_job_id)
        candidate_rerun_ownership = await mark_processing(rerun_run.active_job_id)
        assert candidate_rerun_ownership is not None
        rerun_attempt = next(
            attempt for attempt in rerun_run.questions[0].candidate_attempts if attempt.id == rerun_attempt_id
        )
        assert rerun_attempt.attempt_number == 2
        assert rerun_attempt.status == "pending"
        assert rerun_attempt.judge_attempts[0].status == "pending"
        assert await EvaluationRunService.start_candidate_attempt(
            run_id=run_id,
            owner_user_id=owner_user_id,
            ownership=candidate_rerun_ownership,
            attempt_id=rerun_attempt_id,
        )
        await EvaluationRunService.record_candidate_attempt(
            run_id=run_id,
            owner_user_id=owner_user_id,
            ownership=candidate_rerun_ownership,
            outcome=EvaluationCandidateAttemptUpdate(attempt_id=rerun_attempt_id, status="failed"),
        )
        await save_results(
            candidate_rerun_ownership,
            [{"index": 0, "success": True, "result": None, "error": None}],
        )
        assert await mark_completed(candidate_rerun_ownership)

        judge_rerun_args = {
            "run_id": run_id,
            "owner_user_id": owner_user_id,
            "source_judge_attempt_id": successful_candidate.judge_attempts[0].id,
            "execution_principal": principal,
            "idempotency_key": "judge-rerun-once",
        }
        judge_rerun_id = await EvaluationRunService.rerun_judge_attempt(**judge_rerun_args)
        assert await EvaluationRunService.rerun_judge_attempt(**judge_rerun_args) == judge_rerun_id
        judge_rerun_run = await EvaluationRunService.get_run(run_id=run_id, owner_user_id=owner_user_id)
        assert judge_rerun_run is not None and judge_rerun_run.status == "queued"
        job_ids.add(judge_rerun_run.active_job_id)
        judge_rerun_ownership = await mark_processing(judge_rerun_run.active_job_id)
        assert judge_rerun_ownership is not None
        judge_rerun = next(
            judge
            for judge in judge_rerun_run.questions[0].candidate_attempts[0].judge_attempts
            if judge.id == judge_rerun_id
        )
        assert judge_rerun.attempt_number == 2
        assert await EvaluationRunService.start_judge_attempt(
            run_id=run_id,
            owner_user_id=owner_user_id,
            ownership=judge_rerun_ownership,
            judge_attempt_id=judge_rerun_id,
        )
        second_judge_conversation_id = f"conv_{uuid4().hex[:12]}"
        conversation_ids.append(second_judge_conversation_id)
        async with database.async_session_factory() as session, session.begin():
            session.add(
                Conversation(
                    id=second_judge_conversation_id,
                    owner_user_id=owner_user_id,
                    title="Judge rerun",
                    extra_metadata={},
                    origin_type="experiment",
                    origin_id=judge_rerun_id,
                )
            )
        await EvaluationRunService.record_judge_attempt(
            run_id=run_id,
            owner_user_id=owner_user_id,
            ownership=judge_rerun_ownership,
            outcome=EvaluationJudgeAttemptUpdate(
                judge_attempt_id=judge_rerun_id,
                status="completed",
                conversation_id=second_judge_conversation_id,
                verdict={"verdict": "pass", "reason": "The rerun passed."},
            ),
        )
        await save_results(
            judge_rerun_ownership,
            [{"index": 0, "success": True, "result": None, "error": None}],
        )
        assert await mark_completed(judge_rerun_ownership)

        final = await EvaluationRunService.get_run(run_id=run_id, owner_user_id=owner_user_id)
        assert final is not None and final.status == "completed"
        assert len(final.questions[0].candidate_attempts) == 3
        assert len(final.questions[0].candidate_attempts[0].judge_attempts) == 2
        assert final.questions[0].candidate_attempts[2].status == "failed"

        root_call_id = f"root_{uuid4().hex}"
        child_call_id = f"child_{uuid4().hex}"
        failed_root_call_id = f"failed_root_{uuid4().hex}"
        async with database.async_session_factory() as session, session.begin():
            session.add_all(
                [
                    ConversationRun(
                        id=f"run_{uuid4().hex}",
                        conversation_id=candidate_conversation_id,
                        root_call_id=failed_root_call_id,
                        user_id=owner_user_id,
                        status="failed",
                    ),
                    ExecutionMetric(
                        id=f"metric_{uuid4().hex}",
                        call_id=failed_root_call_id,
                        conversation_id=candidate_conversation_id,
                        execution_type="agent",
                        total_cost=0.4,
                        total_tokens=400,
                        duration_ms=9_000,
                        success=True,
                    ),
                    ConversationRun(
                        id=f"run_{uuid4().hex}",
                        conversation_id=candidate_conversation_id,
                        root_call_id=root_call_id,
                        user_id=owner_user_id,
                        status="completed",
                    ),
                    ExecutionMetric(
                        id=f"metric_{uuid4().hex}",
                        call_id=root_call_id,
                        conversation_id=candidate_conversation_id,
                        execution_type="agent",
                        total_cost=0.1,
                        total_tokens=100,
                        duration_ms=2_000,
                        success=True,
                    ),
                    ExecutionMetric(
                        id=f"metric_{uuid4().hex}",
                        call_id=child_call_id,
                        conversation_id=candidate_conversation_id,
                        execution_type="agent",
                        total_cost=0.2,
                        total_tokens=200,
                        duration_ms=9_000,
                        success=True,
                    ),
                ]
            )
        report = await EvaluationRunService.get_report(run_id=run_id, owner_user_id=owner_user_id)
        assert report is not None
        candidate_report = next(candidate for candidate in report.candidates if candidate.candidate_position == 0)
        assert candidate_report.cost.value == pytest.approx(0.7)
        assert candidate_report.tokens.value == 700
        assert candidate_report.latency.value == pytest.approx(2)

        cancellation_run_id = await EvaluationRunService.create_run(
            owner_user_id=owner_user_id,
            question_set_ids=[question_set_id],
            agent_id="agent-a",
            model_ids=["openai/gpt-5.4-mini"],
            judge_agent_id="judge-agent",
            judge_model_id="openai/gpt-5.4-mini",
            execution_principal=principal,
            idempotency_key="cancel-run-once",
        )
        cancellation_run = await EvaluationRunService.get_run(run_id=cancellation_run_id, owner_user_id=owner_user_id)
        assert cancellation_run is not None and cancellation_run.active_job_id
        cancellation_job_id = cancellation_run.active_job_id
        job_ids.add(cancellation_job_id)

        async with database.async_session_factory() as session, session.begin():
            await session.execute(
                text("UPDATE evaluation_runs SET active_job_id = NULL WHERE id = :run_id"),
                {"run_id": cancellation_run_id},
            )
        with pytest.raises(ValueError, match="no longer matches the job"):
            await EvaluationRunService.cancel_run(
                run_id=cancellation_run_id,
                owner_user_id=owner_user_id,
                job_id=cancellation_job_id,
            )
        async with database.async_session_factory() as session:
            assert (
                await session.scalar(
                    text("SELECT status FROM batch_jobs WHERE id = :job_id"), {"job_id": cancellation_job_id}
                )
                == "queued"
            )

        async with database.async_session_factory() as session, session.begin():
            await session.execute(
                text("UPDATE evaluation_runs SET active_job_id = :job_id WHERE id = :run_id"),
                {"job_id": cancellation_job_id, "run_id": cancellation_run_id},
            )
        assert await EvaluationRunService.cancel_run(
            run_id=cancellation_run_id,
            owner_user_id=owner_user_id,
            job_id=cancellation_job_id,
        )
        assert await EvaluationRunService.cancel_run(
            run_id=cancellation_run_id,
            owner_user_id=owner_user_id,
            job_id=cancellation_job_id,
        )
        async with database.async_session_factory() as session:
            states = (
                await session.execute(
                    text(
                        """
                        SELECT run.status AS run_status, run.active_job_id, job.status AS job_status,
                               job.processed_items,
                               array_agg(DISTINCT candidate.status) AS candidate_statuses,
                               array_agg(DISTINCT judge.status) AS judge_statuses
                        FROM evaluation_runs AS run
                        JOIN batch_jobs AS job ON job.id = :job_id
                        JOIN evaluation_questions AS question ON question.run_id = run.id
                        JOIN evaluation_candidate_attempts AS candidate ON candidate.question_id = question.id
                        JOIN evaluation_judge_attempts AS judge ON judge.candidate_attempt_id = candidate.id
                        WHERE run.id = :run_id
                        GROUP BY run.status, run.active_job_id, job.status, job.processed_items
                        """
                    ),
                    {"job_id": cancellation_job_id, "run_id": cancellation_run_id},
                )
            ).one()
            item_statuses = (
                await session.scalars(
                    text("SELECT status FROM batch_job_items WHERE job_id = :job_id"),
                    {"job_id": cancellation_job_id},
                )
            ).all()
        assert states.run_status == "cancelled"
        assert states.active_job_id is None
        assert states.job_status == "cancelled"
        assert states.processed_items == len(item_statuses) == 2
        assert states.candidate_statuses == ["not_run"]
        assert states.judge_statuses == ["not_run"]
        assert item_statuses == ["cancelled", "cancelled"]
    finally:
        async with database.async_session_factory() as session, session.begin():
            for job_id in job_ids:
                await session.execute(text("DELETE FROM batch_jobs WHERE id = :job_id"), {"job_id": job_id})
            if run_id is not None:
                await session.execute(text("DELETE FROM evaluation_runs WHERE id = :run_id"), {"run_id": run_id})
            if cancellation_run_id is not None:
                await session.execute(
                    text("DELETE FROM evaluation_runs WHERE id = :run_id"), {"run_id": cancellation_run_id}
                )
            if conversation_ids:
                await session.execute(
                    delete(ExecutionMetric).where(ExecutionMetric.conversation_id.in_(conversation_ids))
                )
                await session.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
            if question_set_id is not None:
                await session.execute(
                    text("DELETE FROM evaluation_question_sets WHERE id = :question_set_id"),
                    {"question_set_id": question_set_id},
                )
        await database.close()


async def test_evaluation_failure_updates_job_items_and_run_atomically(monkeypatch) -> None:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()

    async def get_test_database() -> PostgreSQLDatabase:
        return database

    monkeypatch.setattr(evaluation_run_service, "get_database", get_test_database)
    monkeypatch.setattr(job_store, "get_database", get_test_database)
    owner_user_id = canonical_test_user_id(f"eval-fail-{uuid4().hex}")
    principal = authenticated_principal_fixture(user_id=owner_user_id, tenant_name=f"eval-fail-{uuid4().hex}")
    question_set_id: str | None = None
    run_id: str | None = None
    job_id: str | None = None

    try:
        question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=owner_user_id,
            question_set=EvaluationQuestionSetInput(
                name="Failure accounting",
                questions=[EvaluationQuestionInput(question="Test?", expected_answer="Yes.")],
            ),
        )
        run_id = await EvaluationRunService.create_run(
            owner_user_id=owner_user_id,
            question_set_ids=[question_set_id],
            agent_id="agent-a",
            model_ids=["openai/gpt-5.4-mini"],
            judge_agent_id="judge-agent",
            judge_model_id="openai/gpt-5.4-mini",
            execution_principal=principal,
            idempotency_key="failure-atomicity",
        )
        run = await EvaluationRunService.get_run(run_id=run_id, owner_user_id=owner_user_id)
        assert run is not None and run.active_job_id
        job_id = run.active_job_id
        ownership = await mark_processing(job_id)
        assert ownership is not None

        async with database.async_session_factory() as session, session.begin():
            await session.execute(
                text("UPDATE evaluation_runs SET active_job_id = NULL WHERE id = :run_id"), {"run_id": run_id}
            )
        with pytest.raises(ValueError, match="no longer matches the job being failed"):
            await EvaluationRunService.fail_run(
                run_id=run_id,
                owner_user_id=owner_user_id,
                job_id=job_id,
                error="orchestration failed",
                ownership=ownership,
            )
        async with database.async_session_factory() as session:
            job_status = await session.scalar(
                text("SELECT status FROM batch_jobs WHERE id = :job_id"), {"job_id": job_id}
            )
        assert job_status == "processing"

        async with database.async_session_factory() as session, session.begin():
            await session.execute(
                text("UPDATE evaluation_runs SET active_job_id = :job_id WHERE id = :run_id"),
                {"job_id": job_id, "run_id": run_id},
            )
        assert await EvaluationRunService.fail_run(
            run_id=run_id,
            owner_user_id=owner_user_id,
            job_id=job_id,
            error="orchestration failed",
            ownership=ownership,
        )

        async with database.async_session_factory() as session:
            state = (
                await session.execute(
                    text(
                        """
                        SELECT run.status AS run_status, run.active_job_id, job.status AS job_status,
                               job.total_items, job.processed_items,
                               candidate.status AS candidate_status, judge.status AS judge_status,
                               item.status AS item_status
                        FROM evaluation_runs AS run
                        JOIN batch_jobs AS job ON job.id = :job_id
                        JOIN evaluation_questions AS question ON question.run_id = run.id
                        JOIN evaluation_candidate_attempts AS candidate ON candidate.question_id = question.id
                        JOIN evaluation_judge_attempts AS judge ON judge.candidate_attempt_id = candidate.id
                        JOIN batch_job_items AS item ON item.job_id = job.id
                        WHERE run.id = :run_id
                        """
                    ),
                    {"job_id": job_id, "run_id": run_id},
                )
            ).one()
        assert state.run_status == state.job_status == "failed"
        assert state.active_job_id is None
        assert state.processed_items == state.total_items == 1
        assert state.candidate_status == state.judge_status == "not_run"
        assert state.item_status == "failed"
    finally:
        async with database.async_session_factory() as session, session.begin():
            if job_id is not None:
                await session.execute(text("DELETE FROM batch_jobs WHERE id = :job_id"), {"job_id": job_id})
            if run_id is not None:
                await session.execute(text("DELETE FROM evaluation_runs WHERE id = :run_id"), {"run_id": run_id})
            if question_set_id is not None:
                await session.execute(
                    text("DELETE FROM evaluation_question_sets WHERE id = :question_set_id"),
                    {"question_set_id": question_set_id},
                )
        await database.close()
