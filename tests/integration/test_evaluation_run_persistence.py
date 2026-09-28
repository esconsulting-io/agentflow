"""PostgreSQL coverage for durable evaluation jobs and attempt reruns."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable
import contextlib
from dataclasses import replace
from decimal import Decimal
import json
import os
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
import httpx
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import delete, event, select, text

from app.endpoints import (
    batches as batches_endpoint,
    cancellation as cancellation_endpoint,
    conversations as conversations_endpoint,
    evals as evals_endpoint,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal, get_current_user
from framework.agents import shared_registry
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.batch import job_store
from framework.batch.job_store import (
    BatchJobClaimLost,
    get_status,
    mark_completed,
    mark_processing,
    parse_metadata_dict,
    recover_stale_async_jobs,
    save_results,
)
from framework.billing.execution_charges import BillableLineItem, ExecutionCharge
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.budget.context import BudgetSubject
from framework.budget.funder_delivery import deliver_funder_events
from framework.budget.providers import tenant_budget_context
from framework.budget.user_redis import UserCounter, UserRedisCounter
from framework.cancellation import OperationCancelled, await_with_cancellation
from framework.context.tool_context import EVALUATION_SERVICE_IDENTITY, get_tenant_id
from framework.database.base import CONVERSATION_ORIGIN_TYPES
from framework.database.connection import (
    _tenant_database_registry,
    get_current_tenant,
    get_database,
    parse_database_url,
    set_current_tenant,
    tenant_context,
)
from framework.database.migration_models import (
    Conversation,
    ConversationGrant,
    ConversationPart,
    ConversationRun,
    EvaluationRun,
    ExecutionMetric,
)
from framework.database.postgresql import PostgreSQLDatabase
from framework.database.tenant_provisioning import TenantProvisioner
from framework.evals.actor import eval_actor_identity
from framework.evals.judge_input import JUDGE_INSTRUCTIONS
from framework.llm import litellm_service as llm
from framework.llm.litellm_service import _budget_context_for_provider_attempt
from framework.llm.model_registry import ReasoningConfig
from framework.services import ServiceRegistry, evaluation_run_service, outbox_service
from framework.services.evaluation_run_service import (
    EvaluationCandidateAttemptUpdate,
    EvaluationCandidateConfig,
    EvaluationJudgeAttemptUpdate,
    EvaluationQuestionInput,
    EvaluationQuestionSetInput,
    EvaluationRunService,
)
from framework.services.outbox_service import drain_outbox
from framework.utils import redis_pool
from framework.workers.batch_worker import _request_payload_from_job
from scripts.sync_system_catalog import register_runtime_catalog_modules
from tests.component.llm.test_litellm_service_core import _local_charge_plan
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.test_durable_attempt_evidence import record
from tests.unit.framework.billing.test_provider_dispatch_attempt import _price_snapshot
from tests.utils.mock_services import MockLLMService

_CONFIGURED_REDIS_URL = os.getenv("REDIS_URL")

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
            "question_set_ids": [question_set_id],
            "agent_id": "agent-a",
            "candidates": [
                EvaluationCandidateConfig(
                    model_id="openai/gpt-5.4-mini",
                    reasoning=ReasoningConfig(mode="effort", effort="low"),
                ),
                EvaluationCandidateConfig(
                    model_id="openai/gpt-5.4",
                    reasoning=ReasoningConfig(mode="effort", effort="high"),
                ),
            ],
            "judge_agent_id": "judge-agent",
            "judge_model_id": "openai/gpt-5.4-mini",
            "execution_principal": principal,
            "idempotency_key": "create-once",
        }
        run_id = await EvaluationRunService.create_run(**create_args)
        assert await EvaluationRunService.create_run(**create_args) == run_id
        run = await EvaluationRunService.get_run(run_id=run_id)

        assert run is not None
        assert run.status == "queued"
        assert [question.question for question in run.questions] == ["What changed?", "What is next?"]
        assert [[attempt.model_id for attempt in question.candidate_attempts] for question in run.questions] == [
            ["openai/gpt-5.4-mini", "openai/gpt-5.4"],
            ["openai/gpt-5.4-mini", "openai/gpt-5.4"],
        ]
        assert [attempt.reasoning for attempt in run.questions[0].candidate_attempts] == [
            {"mode": "effort", "effort": "low", "reasoning_budget_tokens": None},
            {"mode": "effort", "effort": "high", "reasoning_budget_tokens": None},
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
                        title="Candidate",
                        extra_metadata={},
                        origin_type="experiment",
                        origin_id=successful_candidate.id,
                    ),
                    Conversation(
                        id=judge_conversation_id,
                        title="Judge",
                        extra_metadata={},
                        origin_type="experiment",
                        origin_id=successful_candidate.judge_attempts[0].id,
                    ),
                ]
            )

        assert await EvaluationRunService.start_candidate_attempt(
            run_id=run_id,
            ownership=ownership,
            attempt_id=successful_candidate.id,
        )
        await EvaluationRunService.record_attempt_conversation_id(
            run_id=run_id,
            ownership=ownership,
            attempt_id=successful_candidate.id,
            attempt_type="candidate",
            conversation_id=candidate_conversation_id,
        )
        await EvaluationRunService.record_candidate_attempt(
            run_id=run_id,
            ownership=ownership,
            outcome=EvaluationCandidateAttemptUpdate(
                attempt_id=successful_candidate.id,
                status="completed",
                conversation_id=candidate_conversation_id,
                candidate_answer="The release added evaluation runs.",
            ),
        )
        persisted_candidate = await EvaluationRunService.get_run(run_id=run_id)
        assert persisted_candidate is not None
        assert persisted_candidate.questions[0].candidate_attempts[0].candidate_answer == (
            "The release added evaluation runs."
        )
        assert await EvaluationRunService.start_judge_attempt(
            run_id=run_id,
            ownership=ownership,
            judge_attempt_id=successful_candidate.judge_attempts[0].id,
        )
        await EvaluationRunService.record_attempt_conversation_id(
            run_id=run_id,
            ownership=ownership,
            attempt_id=successful_candidate.judge_attempts[0].id,
            attempt_type="judge",
            conversation_id=judge_conversation_id,
        )
        await EvaluationRunService.record_judge_attempt(
            run_id=run_id,
            ownership=ownership,
            outcome=EvaluationJudgeAttemptUpdate(
                judge_attempt_id=successful_candidate.judge_attempts[0].id,
                status="completed",
                conversation_id=judge_conversation_id,
                verdict={"verdict": "pass", "reason": "The expected behavior was observed."},
            ),
        )
        persisted_result = await EvaluationRunService.get_run(run_id=run_id)
        assert persisted_result is not None
        persisted_question = persisted_result.questions[0]
        persisted_candidate_attempt = next(
            attempt for attempt in persisted_question.candidate_attempts if attempt.id == successful_candidate.id
        )
        assert persisted_question.expected_answer == "The release changed."
        assert persisted_candidate_attempt.candidate_answer == "The release added evaluation runs."
        assert persisted_candidate_attempt.conversation_id == candidate_conversation_id
        assert persisted_candidate_attempt.judge_attempts[0].verdict == {
            "verdict": "pass",
            "reason": "The expected behavior was observed.",
        }
        assert persisted_candidate_attempt.judge_attempts[0].conversation_id == judge_conversation_id

        assert await EvaluationRunService.start_candidate_attempt(
            run_id=run_id,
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
            ownership=recovered_ownership,
            attempt_id=rerun_source.id,
        )
        with pytest.raises(BatchJobClaimLost):
            await EvaluationRunService.record_candidate_attempt(
                run_id=run_id,
                ownership=ownership,
                outcome=EvaluationCandidateAttemptUpdate(attempt_id=rerun_source.id, status="failed"),
            )
        ownership = recovered_ownership
        recovered_run = await EvaluationRunService.get_run(run_id=run_id)
        assert recovered_run is not None
        assert recovered_run.questions[0].candidate_attempts[1].status == "unknown"
        assert recovered_run.questions[0].candidate_attempts[1].judge_attempts[0].status == "not_run"
        for pending_candidate in recovered_run.questions[1].candidate_attempts:
            assert await EvaluationRunService.start_candidate_attempt(
                run_id=run_id,
                ownership=ownership,
                attempt_id=pending_candidate.id,
            )
            await EvaluationRunService.record_candidate_attempt(
                run_id=run_id,
                ownership=ownership,
                outcome=EvaluationCandidateAttemptUpdate(
                    attempt_id=pending_candidate.id,
                    status="failed",
                    error_category="tenant_budget",
                ),
            )
        completed_run = await EvaluationRunService.get_run(run_id=run_id)
        assert completed_run is not None and completed_run.status == "completed"
        assert completed_run.questions[0].candidate_attempts[1].judge_attempts[0].status == "not_run"
        assert completed_run.questions[1].candidate_attempts[0].error_category == "tenant_budget"
        await save_results(
            ownership,
            [{"index": index, "success": True, "result": None, "error": None} for index in range(4)],
        )
        assert await mark_completed(ownership)

        candidate_rerun_args = {
            "run_id": run_id,
            "source_attempt_id": rerun_source.id,
            "execution_principal": principal,
            "idempotency_key": "candidate-rerun-once",
        }
        rerun_attempt_id = await EvaluationRunService.rerun_candidate_attempt(**candidate_rerun_args)
        assert await EvaluationRunService.rerun_candidate_attempt(**candidate_rerun_args) == rerun_attempt_id
        rerun_run = await EvaluationRunService.get_run(run_id=run_id)
        assert rerun_run is not None and rerun_run.status == "queued"
        job_ids.add(rerun_run.active_job_id)
        candidate_rerun_ownership = await mark_processing(rerun_run.active_job_id)
        assert candidate_rerun_ownership is not None
        rerun_attempt = next(
            attempt for attempt in rerun_run.questions[0].candidate_attempts if attempt.id == rerun_attempt_id
        )
        assert rerun_attempt.attempt_number == 2
        assert rerun_attempt.reasoning == rerun_source.reasoning
        assert rerun_attempt.status == "pending"
        assert rerun_attempt.judge_attempts[0].status == "pending"
        original_successful_attempt = next(
            attempt for attempt in rerun_run.questions[0].candidate_attempts if attempt.id == successful_candidate.id
        )
        original_failed_attempt = next(
            attempt for attempt in rerun_run.questions[0].candidate_attempts if attempt.id == rerun_source.id
        )
        assert original_successful_attempt.candidate_answer == "The release added evaluation runs."
        assert original_failed_attempt.status == "unknown"
        assert original_failed_attempt.judge_attempts[0].status == "not_run"
        assert rerun_attempt.candidate_answer is None
        assert await EvaluationRunService.start_candidate_attempt(
            run_id=run_id,
            ownership=candidate_rerun_ownership,
            attempt_id=rerun_attempt_id,
        )
        await EvaluationRunService.record_candidate_attempt(
            run_id=run_id,
            ownership=candidate_rerun_ownership,
            outcome=EvaluationCandidateAttemptUpdate(
                attempt_id=rerun_attempt_id,
                status="failed",
                error_category="provider_rate_limit",
            ),
        )
        await save_results(
            candidate_rerun_ownership,
            [{"index": 0, "success": True, "result": None, "error": None}],
        )
        assert await mark_completed(candidate_rerun_ownership)

        judge_rerun_args = {
            "run_id": run_id,
            "source_judge_attempt_id": successful_candidate.judge_attempts[0].id,
            "execution_principal": principal,
            "idempotency_key": "judge-rerun-once",
        }
        judge_rerun_id = await EvaluationRunService.rerun_judge_attempt(**judge_rerun_args)
        assert await EvaluationRunService.rerun_judge_attempt(**judge_rerun_args) == judge_rerun_id
        judge_rerun_run = await EvaluationRunService.get_run(run_id=run_id)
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
            ownership=judge_rerun_ownership,
            judge_attempt_id=judge_rerun_id,
        )
        second_judge_conversation_id = f"conv_{uuid4().hex[:12]}"
        conversation_ids.append(second_judge_conversation_id)
        async with database.async_session_factory() as session, session.begin():
            session.add(
                Conversation(
                    id=second_judge_conversation_id,
                    title="Judge rerun",
                    extra_metadata={},
                    origin_type="experiment",
                    origin_id=judge_rerun_id,
                )
            )
        await EvaluationRunService.record_judge_attempt(
            run_id=run_id,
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

        final = await EvaluationRunService.get_run(run_id=run_id)
        assert final is not None and final.status == "completed"
        assert len(final.questions[0].candidate_attempts) == 3
        assert len(final.questions[0].candidate_attempts[0].judge_attempts) == 2
        assert final.questions[0].candidate_attempts[2].status == "failed"
        assert final.questions[0].candidate_attempts[2].error_category == "provider_rate_limit"

        root_call_id = f"root_{uuid4().hex}"
        child_call_id = f"child_{uuid4().hex}"
        failed_root_call_id = f"failed_root_{uuid4().hex}"
        first_judge_root_call_id = f"judge_root_{uuid4().hex}"
        rerun_judge_root_call_id = f"judge_root_{uuid4().hex}"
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
                    ConversationRun(
                        id=f"run_{uuid4().hex}",
                        conversation_id=judge_conversation_id,
                        root_call_id=first_judge_root_call_id,
                        user_id=owner_user_id,
                        status="completed",
                    ),
                    ExecutionMetric(
                        id=f"metric_{uuid4().hex}",
                        call_id=first_judge_root_call_id,
                        conversation_id=judge_conversation_id,
                        execution_type="agent",
                        total_cost=0.04,
                        total_tokens=40,
                        duration_ms=500,
                        success=True,
                    ),
                    ConversationRun(
                        id=f"run_{uuid4().hex}",
                        conversation_id=second_judge_conversation_id,
                        root_call_id=rerun_judge_root_call_id,
                        user_id=owner_user_id,
                        status="completed",
                    ),
                    ExecutionMetric(
                        id=f"metric_{uuid4().hex}",
                        call_id=rerun_judge_root_call_id,
                        conversation_id=second_judge_conversation_id,
                        execution_type="agent",
                        total_cost=0.05,
                        total_tokens=50,
                        duration_ms=600,
                        success=True,
                    ),
                ]
            )
        report = (await EvaluationRunService.get_reports([await EvaluationRunService.get_run(run_id=run_id)]))[run_id]
        candidate_report = next(candidate for candidate in report.candidates if candidate.candidate_position == 0)
        assert candidate_report.cost.value == pytest.approx(0.7)
        assert candidate_report.tokens.value == 700
        assert candidate_report.latency.value == pytest.approx(2)
        assert report.total_cost.status == "incomplete"
        assert report.total_cost.value is None
        assert report.total_execution_time.status == "incomplete"
        assert report.questions[0].total_cost.status == "incomplete"
        assert report.questions[1].total_cost.value == 0

        async with database.async_session_factory() as session, session.begin():
            await session.execute(
                text("UPDATE evaluation_judge_attempts SET status = 'running' WHERE id = :judge_id"),
                {"judge_id": judge_rerun_id},
            )
        with pytest.raises(ValueError, match="judge attempt is terminal"):
            await EvaluationRunService.rerun_candidate_attempt(
                run_id=run_id,
                source_attempt_id=successful_candidate.id,
                execution_principal=principal,
                idempotency_key="candidate-rerun-while-judge-active",
            )
        async with database.async_session_factory() as session, session.begin():
            await session.execute(
                text("UPDATE evaluation_judge_attempts SET status = 'completed' WHERE id = :judge_id"),
                {"judge_id": judge_rerun_id},
            )

        question_rerun_args = {
            "run_id": run_id,
            "question_id": final.questions[0].id,
            "execution_principal": principal,
            "idempotency_key": "question-rerun-once",
        }
        original_question_attempt_ids = {attempt.id for attempt in final.questions[0].candidate_attempts}
        await EvaluationRunService.rerun_question(**question_rerun_args)
        await EvaluationRunService.rerun_question(**question_rerun_args)
        question_rerun_run = await EvaluationRunService.get_run(run_id=run_id)
        assert question_rerun_run is not None and question_rerun_run.status == "queued"
        assert question_rerun_run.active_job_id
        job_ids.add(question_rerun_run.active_job_id)
        question_rerun_attempts = question_rerun_run.questions[0].candidate_attempts
        new_question_attempts = [
            attempt for attempt in question_rerun_attempts if attempt.id not in original_question_attempt_ids
        ]
        assert [(attempt.model_id, attempt.attempt_number) for attempt in new_question_attempts] == [
            ("openai/gpt-5.4-mini", 2),
            ("openai/gpt-5.4", 3),
        ]
        assert all(
            attempt.status == "pending" and len(attempt.judge_attempts) == 1 for attempt in new_question_attempts
        )
        assert next(
            attempt for attempt in question_rerun_attempts if attempt.id == successful_candidate.id
        ).candidate_answer == ("The release added evaluation runs.")
        assert next(attempt for attempt in question_rerun_attempts if attempt.id == rerun_source.id).status == "unknown"
        async with database.async_session_factory() as session:
            item_count = await session.scalar(
                text("SELECT count(*) FROM batch_job_items WHERE job_id = :job_id"),
                {"job_id": question_rerun_run.active_job_id},
            )
        assert item_count == len(new_question_attempts) == 2

        cancellation_run_id = await EvaluationRunService.create_run(
            question_set_ids=[question_set_id],
            agent_id="agent-a",
            candidates=[EvaluationCandidateConfig(model_id="openai/gpt-5.4-mini", reasoning=ReasoningConfig())],
            judge_agent_id="judge-agent",
            judge_model_id="openai/gpt-5.4-mini",
            execution_principal=principal,
            idempotency_key="cancel-run-once",
        )
        cancellation_run = await EvaluationRunService.get_run(run_id=cancellation_run_id)
        assert cancellation_run is not None and cancellation_run.active_job_id
        cancellation_job_id = cancellation_run.active_job_id
        job_ids.add(cancellation_job_id)

        async with database.async_session_factory() as session, session.begin():
            await session.execute(
                text("UPDATE evaluation_runs SET active_job_id = NULL WHERE id = :run_id"),
                {"run_id": cancellation_run_id},
            )
        with pytest.raises(ValueError, match="no longer matches its job"):
            await EvaluationRunService.cancel_run(run_id=cancellation_run_id)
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
        # An unclaimed job is closed by the cancellation itself; cancelling again changes nothing.
        assert await EvaluationRunService.cancel_run(run_id=cancellation_run_id) == []
        assert await EvaluationRunService.cancel_run(run_id=cancellation_run_id) == []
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


async def test_evaluation_report_totals_include_candidate_and_judge_spend(monkeypatch) -> None:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()

    async def get_test_database() -> PostgreSQLDatabase:
        return database

    monkeypatch.setattr(evaluation_run_service, "get_database", get_test_database)
    monkeypatch.setattr(job_store, "get_database", get_test_database)
    owner_user_id = canonical_test_user_id(f"eval-report-{uuid4().hex}")
    principal = authenticated_principal_fixture(user_id=owner_user_id, tenant_name=f"eval-report-{uuid4().hex}")
    run_id: str | None = None
    question_set_id: str | None = None
    job_id: str | None = None
    conversation_ids = [f"conv_{uuid4().hex[:12]}", f"conv_{uuid4().hex[:12]}"]

    try:
        question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=owner_user_id,
            question_set=EvaluationQuestionSetInput(
                name="Report totals",
                questions=[EvaluationQuestionInput(question="Add two numbers", expected_answer="4")],
            ),
        )
        run_id = await EvaluationRunService.create_run(
            question_set_ids=[question_set_id],
            agent_id="agent-a",
            candidates=[EvaluationCandidateConfig(model_id="openai/gpt-5.4-mini", reasoning=ReasoningConfig())],
            judge_agent_id="judge-agent",
            judge_model_id="openai/gpt-5.4-mini",
            execution_principal=principal,
            idempotency_key="report-total-once",
        )
        run = await EvaluationRunService.get_run(run_id=run_id)
        assert run is not None and run.active_job_id
        job_id = run.active_job_id
        ownership = await mark_processing(job_id)
        assert ownership is not None
        candidate = run.questions[0].candidate_attempts[0]
        judge = candidate.judge_attempts[0]

        async with database.async_session_factory() as session, session.begin():
            session.add_all(
                [
                    Conversation(
                        id=conversation_ids[0],
                        title="Candidate",
                        extra_metadata={},
                        origin_type="experiment",
                        origin_id=candidate.id,
                    ),
                    Conversation(
                        id=conversation_ids[1],
                        title="Judge",
                        extra_metadata={},
                        origin_type="experiment",
                        origin_id=judge.id,
                    ),
                ]
            )

        assert await EvaluationRunService.start_candidate_attempt(
            run_id=run_id,
            ownership=ownership,
            attempt_id=candidate.id,
        )
        await EvaluationRunService.record_attempt_conversation_id(
            run_id=run_id,
            ownership=ownership,
            attempt_id=candidate.id,
            attempt_type="candidate",
            conversation_id=conversation_ids[0],
        )
        await EvaluationRunService.record_candidate_attempt(
            run_id=run_id,
            ownership=ownership,
            outcome=EvaluationCandidateAttemptUpdate(
                attempt_id=candidate.id,
                status="completed",
                conversation_id=conversation_ids[0],
                candidate_answer="4",
            ),
        )
        assert await EvaluationRunService.start_judge_attempt(
            run_id=run_id,
            ownership=ownership,
            judge_attempt_id=judge.id,
        )
        await EvaluationRunService.record_attempt_conversation_id(
            run_id=run_id,
            ownership=ownership,
            attempt_id=judge.id,
            attempt_type="judge",
            conversation_id=conversation_ids[1],
        )
        await EvaluationRunService.record_judge_attempt(
            run_id=run_id,
            ownership=ownership,
            outcome=EvaluationJudgeAttemptUpdate(
                judge_attempt_id=judge.id,
                status="completed",
                conversation_id=conversation_ids[1],
                verdict={"verdict": "pass", "reason": "The expected response was produced."},
            ),
        )

        async with database.async_session_factory() as session, session.begin():
            for conversation_id, cost, tokens, duration_ms in [
                (conversation_ids[0], 0.12, 120, 1_250),
                (conversation_ids[1], 0.03, 30, 400),
            ]:
                call_id = f"eval_root_{uuid4().hex}"
                session.add_all(
                    [
                        ConversationRun(
                            id=f"run_{uuid4().hex}",
                            conversation_id=conversation_id,
                            root_call_id=call_id,
                            user_id=owner_user_id,
                            status="completed",
                        ),
                        ExecutionMetric(
                            id=f"metric_{uuid4().hex}",
                            call_id=call_id,
                            conversation_id=conversation_id,
                            execution_type="agent",
                            total_cost=cost,
                            total_tokens=tokens,
                            duration_ms=duration_ms,
                            success=True,
                        ),
                    ]
                )

        await save_results(ownership, [{"index": 0, "success": True, "result": None, "error": None}])
        assert await mark_completed(ownership)
        report = (await EvaluationRunService.get_reports([await EvaluationRunService.get_run(run_id=run_id)]))[run_id]
        assert report.total_cost.value == pytest.approx(0.15)
        assert report.total_execution_time.value == pytest.approx(1.65)
        assert report.questions[0].total_cost.value == pytest.approx(0.15)
        assert report.questions[0].total_execution_time.value == pytest.approx(1.65)

        listed_runs, _ = await EvaluationRunService.list_runs(limit=50, offset=0)
        (listed_run,) = [listed for listed in listed_runs if listed.id == run_id]
        assert listed_run.first_question == "Add two numbers"
        assert listed_run.question_count == 1
        assert listed_run.candidate_attempt_count == 1
        assert listed_run.total_cost.value == pytest.approx(report.total_cost.value)
        assert listed_run.total_execution_time.value == pytest.approx(report.total_execution_time.value)
    finally:
        async with database.async_session_factory() as session, session.begin():
            if job_id is not None:
                await session.execute(text("DELETE FROM batch_jobs WHERE id = :job_id"), {"job_id": job_id})
            if run_id is not None:
                await session.execute(text("DELETE FROM evaluation_runs WHERE id = :run_id"), {"run_id": run_id})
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


async def test_evaluation_runs_list_query_count_is_constant_as_attempts_grow(monkeypatch) -> None:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()

    async def get_test_database() -> PostgreSQLDatabase:
        return database

    monkeypatch.setattr(evaluation_run_service, "get_database", get_test_database)
    monkeypatch.setattr(job_store, "get_database", get_test_database)
    owner_user_id = canonical_test_user_id(f"eval-list-{uuid4().hex}")
    principal = authenticated_principal_fixture(user_id=owner_user_id, tenant_name=f"eval-list-{uuid4().hex}")
    question_set_id: str | None = None
    job_ids: list[str] = []
    run_ids: list[str] = []
    listener_installed = False
    query_count = 0

    def count_queries(connection, cursor, statement, parameters, context, executemany) -> None:  # noqa: ARG001
        nonlocal query_count
        query_count += 1

    try:
        # The list is tenant-wide, so rows other tests left in this tenant stay in the total.
        _, runs_before = await EvaluationRunService.list_runs(limit=1, offset=0)
        question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=owner_user_id,
            question_set=EvaluationQuestionSetInput(
                name="List scaling",
                questions=[EvaluationQuestionInput(question="What changed?", expected_answer="The answer changed.")],
            ),
        )
        for index, model_ids in enumerate(
            (["openai/gpt-5.4-mini"], ["openai/gpt-5.4-mini", "openai/gpt-5.4", "openai/gpt-5.4-nano"])
        ):
            run_id = await EvaluationRunService.create_run(
                question_set_ids=[question_set_id],
                agent_id="agent-a",
                candidates=[
                    EvaluationCandidateConfig(model_id=model_id, reasoning=ReasoningConfig()) for model_id in model_ids
                ],
                judge_agent_id="judge-agent",
                judge_model_id="openai/gpt-5.4-mini",
                execution_principal=principal,
                idempotency_key=f"list-scaling-{index}",
            )
            run_ids.append(run_id)
            run = await EvaluationRunService.get_run(run_id=run_id)
            assert run is not None and run.active_job_id
            job_ids.append(run.active_job_id)

        assert database.engine is not None
        event.listen(database.engine.sync_engine, "before_cursor_execute", count_queries)
        listener_installed = True
        runs, total = await EvaluationRunService.list_runs(limit=50, offset=0)

        assert total == runs_before + 2
        assert [(run.created_at, run.id) for run in runs] == sorted(
            ((run.created_at, run.id) for run in runs), reverse=True
        )
        assert {run.id: (run.owner_user_id, run.candidate_attempt_count) for run in runs[:2]} == {
            run_ids[0]: (owner_user_id, 1),
            run_ids[1]: (owner_user_id, 3),
        }
        assert query_count == 3
    finally:
        if listener_installed and database.engine is not None:
            event.remove(database.engine.sync_engine, "before_cursor_execute", count_queries)
        async with database.async_session_factory() as session, session.begin():
            if job_ids:
                await session.execute(
                    text("DELETE FROM batch_jobs WHERE id = ANY(CAST(:job_ids AS text[]))"), {"job_ids": job_ids}
                )
            if run_ids:
                await session.execute(
                    text("DELETE FROM evaluation_runs WHERE id = ANY(CAST(:run_ids AS text[]))"),
                    {"run_ids": run_ids},
                )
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
            question_set_ids=[question_set_id],
            agent_id="agent-a",
            candidates=[EvaluationCandidateConfig(model_id="openai/gpt-5.4-mini", reasoning=ReasoningConfig())],
            judge_agent_id="judge-agent",
            judge_model_id="openai/gpt-5.4-mini",
            execution_principal=principal,
            idempotency_key="failure-atomicity",
        )
        run = await EvaluationRunService.get_run(run_id=run_id)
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


async def test_recovered_run_marks_interrupted_judge_unknown_without_redispatch(monkeypatch) -> None:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()

    async def get_test_database() -> PostgreSQLDatabase:
        return database

    monkeypatch.setattr(evaluation_run_service, "get_database", get_test_database)
    monkeypatch.setattr(job_store, "get_database", get_test_database)
    owner_user_id = canonical_test_user_id(f"eval-recovery-{uuid4().hex}")
    principal = authenticated_principal_fixture(user_id=owner_user_id, tenant_name=f"eval-recovery-{uuid4().hex}")
    question_set_id: str | None = None
    run_id: str | None = None
    job_id: str | None = None
    conversation_ids: list[str] = []

    try:
        question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=owner_user_id,
            question_set=EvaluationQuestionSetInput(
                name="Interrupted judge recovery",
                questions=[EvaluationQuestionInput(question="What is the answer?", expected_answer="42")],
            ),
        )
        run_id = await EvaluationRunService.create_run(
            question_set_ids=[question_set_id],
            agent_id="agent-a",
            candidates=[EvaluationCandidateConfig(model_id="openai/gpt-5.4-mini", reasoning=ReasoningConfig())],
            judge_agent_id="judge-agent",
            judge_model_id="openai/gpt-5.4-mini",
            execution_principal=principal,
            idempotency_key="recover-interrupted-judge",
        )
        run = await EvaluationRunService.get_run(run_id=run_id)
        assert run is not None and run.active_job_id
        job_id = run.active_job_id
        candidate = run.questions[0].candidate_attempts[0]
        judge = candidate.judge_attempts[0]
        candidate_conversation_id, judge_conversation_id = (f"conv_{uuid4().hex[:12]}" for _ in range(2))
        conversation_ids.extend((candidate_conversation_id, judge_conversation_id))

        async with database.async_session_factory() as session, session.begin():
            session.add_all(
                [
                    Conversation(
                        id=candidate_conversation_id,
                        title="Candidate",
                        extra_metadata={},
                        origin_type="experiment",
                        origin_id=candidate.id,
                    ),
                    Conversation(
                        id=judge_conversation_id,
                        title="Interrupted judge",
                        extra_metadata={},
                        origin_type="experiment",
                        origin_id=judge.id,
                    ),
                ]
            )

        ownership = await mark_processing(job_id)
        assert ownership is not None
        assert await EvaluationRunService.start_candidate_attempt(
            run_id=run_id,
            ownership=ownership,
            attempt_id=candidate.id,
        )
        await EvaluationRunService.record_attempt_conversation_id(
            run_id=run_id,
            ownership=ownership,
            attempt_id=candidate.id,
            attempt_type="candidate",
            conversation_id=candidate_conversation_id,
        )
        await EvaluationRunService.record_candidate_attempt(
            run_id=run_id,
            ownership=ownership,
            outcome=EvaluationCandidateAttemptUpdate(
                attempt_id=candidate.id,
                status="completed",
                conversation_id=candidate_conversation_id,
                candidate_answer="42",
            ),
        )
        assert await EvaluationRunService.start_judge_attempt(
            run_id=run_id,
            ownership=ownership,
            judge_attempt_id=judge.id,
        )
        await EvaluationRunService.record_attempt_conversation_id(
            run_id=run_id,
            ownership=ownership,
            attempt_id=judge.id,
            attempt_type="judge",
            conversation_id=judge_conversation_id,
        )

        async with database.async_session_factory() as session, session.begin():
            await session.execute(
                text("UPDATE batch_jobs SET lease_expires_at = now() - interval '1 second' WHERE id = :job_id"),
                {"job_id": job_id},
            )
        assert await recover_stale_async_jobs(tenant_id=principal.tenant_name) == 1

        recovered_ownership = await mark_processing(job_id)
        assert recovered_ownership is not None
        provider_chat = AsyncMock()
        monkeypatch.setattr(
            evals_endpoint,
            "_existing_chat_response_payload",
            AsyncMock(return_value={"assistant_message": "42", "run_status": "completed"}),
        )
        monkeypatch.setattr(evals_endpoint, "_chat_with_agent_impl", provider_chat)

        await evals_endpoint._execute_evaluation_run(
            run_id=run_id,
            current_user=principal,
            pending_items=await job_store.get_pending_items(job_id, limit=4),
            ownership=recovered_ownership,
        )
        assert await mark_completed(recovered_ownership)
        provider_chat.assert_not_awaited()

        persisted = await EvaluationRunService.get_run(run_id=run_id)
        assert persisted is not None and persisted.status == "completed"
        recovered_candidate = persisted.questions[0].candidate_attempts[0]
        assert recovered_candidate.status == "completed"
        assert recovered_candidate.candidate_answer == "42"
        assert len(recovered_candidate.judge_attempts) == 1
        assert recovered_candidate.judge_attempts[0].status == "unknown"
        assert recovered_candidate.judge_attempts[0].conversation_id == judge_conversation_id
    finally:
        async with database.async_session_factory() as session, session.begin():
            if job_id is not None:
                await session.execute(text("DELETE FROM batch_jobs WHERE id = :job_id"), {"job_id": job_id})
            if run_id is not None:
                await session.execute(text("DELETE FROM evaluation_runs WHERE id = :run_id"), {"run_id": run_id})
            if conversation_ids:
                await session.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
            if question_set_id is not None:
                await session.execute(
                    text("DELETE FROM evaluation_question_sets WHERE id = :question_set_id"),
                    {"question_set_id": question_set_id},
                )
        await database.close()


_LINK_QUESTION = "Share this conversation link."
_SEARCH_QUESTION = "Search this conversation for the word ready."


class _SharingScriptedLLM(MockLLMService):
    """Each candidate calls one live tool that reads its own conversation as the acting principal, and every provider
    call records the budget actor that admission would charge it to."""

    def __init__(self) -> None:
        super().__init__()
        self.tool_call_ids: list[str] = []
        self.budget_actors: list[str] = []

    async def create_chat_completion(self, *args, context=None, **kwargs):
        self.budget_actors.append(_budget_context_for_provider_attempt(context).actor_subject.subject_id)
        return await super().create_chat_completion(*args, context=context, **kwargs)

    def _get_intelligent_response(self, messages, tools):
        user_text = "\n".join(str(message.get("content")) for message in messages if message.get("role") == "user")
        if JUDGE_INSTRUCTIONS.splitlines()[0] in user_text:
            return json.dumps({"verdict": "pass", "reason": "The answer matches."}), None
        if any(message.get("role") == "tool" for message in messages):
            return "ready", None
        tool, arguments = (
            ("get_current_conversation_link", {"label": "Evaluation"})
            if _LINK_QUESTION in user_text
            else ("search_current_conversation", {"query": "ready"})
        )
        # Conversation part ids derive from provider tool-call ids, so every call needs its own.
        self.tool_call_ids.append(f"call_{uuid4().hex}")
        return None, [
            SimpleNamespace(
                id=self.tool_call_ids[-1], function=SimpleNamespace(name=tool, arguments=json.dumps(arguments))
            )
        ]


async def test_evaluations_are_shared_by_every_user_of_the_tenant(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a tenant user cannot list, read, report on, open the conversations of, or rerun a run someone else
    launched; when a rerun is acted or funded by the launcher instead of the user who asked for it, or takes the run
    away from its launcher; when a user of another tenant can see or act on any of it; when a non-admin can change
    someone else's question set or a tenant admin cannot; when a candidate or judge conversation is owned by a person,
    is not shared read-only with the tenant, or shows up in anyone's conversation list, search or counts; when an
    environment question stops running as the environment persona; or when a candidate's own tools lose access to its
    conversation."""
    register_runtime_catalog_modules()
    db = await get_database()
    await bootstrap_tenant(db)
    agent = await db.get_agent_by_name("MainAgent")
    assert agent is not None
    monkeypatch.setattr(evals_endpoint, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    monkeypatch.setenv("AGENTFLOW_WEB_BASE_URL", "https://app.agentflow.test")
    llm = _SharingScriptedLLM()
    ServiceRegistry.register("llm_service", llm)
    monkeypatch.setattr(shared_registry, "_agent_registry", DatabaseBackedRegistry(cache_enabled=False))

    tenant = os.environ["TENANT"]

    def tenant_user(label: str, tenant_name: str = tenant, **kwargs) -> AuthenticatedPrincipal:
        user_id = canonical_test_user_id(f"eval-{label}-{uuid4().hex}")
        actor = BudgetSubject(provider="default", subject_type="user", subject_id=user_id)
        return authenticated_principal_fixture(
            user_id=user_id,
            tenant_name=tenant_name,
            runtime_budget_context=tenant_budget_context(tenant_name).model_copy(update={"actor_subject": actor}),
            **kwargs,
        )

    launcher = tenant_user("launcher")
    teammate = tenant_user("teammate")
    admin = tenant_user("admin", token_scopes=["agentflow:admin"])
    caller = {"principal": launcher}

    async def current_principal() -> AuthenticatedPrincipal:
        # Production's auth middleware binds the caller's tenant database the same way.
        set_current_tenant(caller["principal"].tenant_name)
        return caller["principal"]

    app = FastAPI()
    app.include_router(evals_endpoint.router, prefix="/api/v1")
    app.include_router(conversations_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[get_current_principal] = current_principal
    evaluation_owner = EVALUATION_SERVICE_IDENTITY.user_id
    persona = eval_actor_identity().user_id
    other_tenant = f"eval-sharing-{uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    if not await provisioner.create_database(other_tenant):
        raise RuntimeError(f"Disposable evaluation tenant already exists: {other_tenant}")
    run_id: str | None = None

    async def process_active_job(client: AsyncClient) -> dict:
        run = await EvaluationRunService.get_run(run_id=run_id)
        assert run is not None
        job = await get_status(run.active_job_id)
        assert job is not None
        metadata = parse_metadata_dict(job["metadata"])
        assert metadata is not None
        await evals_endpoint.process_evaluation_run_job(
            job_id=job["id"],
            request_payload=_request_payload_from_job(job, metadata),
            budget_context=metadata["budget_context"],
            tenant_id=tenant,
            user_id=job["created_by_user_id"],
        )
        response = await client.get(f"/api/v1/evals/runs/{run_id}")
        assert response.status_code == 200, response.text
        return response.json() | {"job_created_by": job["created_by_user_id"]}

    try:
        await provisioner.run_migrations(other_tenant)
        outsider = tenant_user("outsider", other_tenant)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            control = await client.post("/api/v1/conversations", json={"title": "ready control"})
            assert control.status_code == 200, control.text
            control_id = control.json()["conversation"]["id"]
            question_set_ids = []
            for eval_environment, question, expected in (
                ("core", _LINK_QUESTION, "A conversation link."),
                (None, _SEARCH_QUESTION, "ready"),
            ):
                response = await client.post(
                    "/api/v1/evals/question-sets",
                    json={
                        "name": f"Sharing {uuid4().hex}",
                        "eval_environment": eval_environment,
                        "questions": [{"question": question, "expected_answer": expected}],
                    },
                )
                assert response.status_code == 201, response.text
                question_set_ids.append(response.json()["id"])
            response = await client.post(
                "/api/v1/evals/runs",
                headers={"Idempotency-Key": f"sharing-{uuid4().hex}"},
                json={
                    "question_set_ids": question_set_ids,
                    "agent_id": agent.id,
                    "candidates": [{"model_id": "openai/gpt-5.4-mini", "reasoning": {"mode": "omitted"}}],
                },
            )
            assert response.status_code == 202, response.text
            run_id = response.json()["id"]
            launched = await process_active_job(client)
            launch_budget_actors = set(llm.budget_actors)
            llm.budget_actors.clear()

            caller["principal"] = teammate
            listed_runs = (await client.get("/api/v1/evals/runs")).json()["runs"]
            report = await client.get(f"/api/v1/evals/runs/{run_id}/report")
            (plain_source,) = launched["questions"][1]["candidate_attempts"]
            response = await client.post(
                f"/api/v1/evals/runs/{run_id}/candidate-attempts/{plain_source['id']}/rerun",
                headers={"Idempotency-Key": f"sharing-rerun-{uuid4().hex}"},
            )
            assert response.status_code == 202, response.text
            rerun = await process_active_job(client)

            (environment_attempt,) = rerun["questions"][0]["candidate_attempts"]
            plain_attempts = rerun["questions"][1]["candidate_attempts"]
            attempts = [environment_attempt, *plain_attempts]
            assert [attempt["status"] for attempt in attempts] == ["completed", "completed", "completed"]
            assert [judge["status"] for attempt in attempts for judge in attempt["judge_attempts"]] == [
                "completed",
                "completed",
                "completed",
            ]
            environment_id = environment_attempt["conversation_id"]
            plain_ids = [attempt["conversation_id"] for attempt in plain_attempts]
            judge_ids = [attempt["judge_attempts"][0]["conversation_id"] for attempt in attempts]
            rerun_ids = {plain_ids[1], judge_ids[2]}
            evaluation_ids = sorted([environment_id, *plain_ids, *judge_ids])

            timeline_status = {}
            for principal in (launcher, teammate):
                caller["principal"] = principal
                for conversation_id in evaluation_ids:
                    response = await client.get(f"/api/v1/conversations/{conversation_id}/timeline")
                    timeline_status[(principal.user_id, conversation_id)] = response.status_code
            caller["principal"] = teammate
            evals_route = await client.get("/api/v1/evals")
            caller["principal"] = launcher
            all_origins = ",".join(sorted(CONVERSATION_ORIGIN_TYPES))
            listed = {}
            for params in (
                {},
                {"origin_type": "experiment"},
                {"origin_type": all_origins},
                {"exclude_origin_type": "user_chat"},
            ):
                response = await client.get("/api/v1/conversations", params=params)
                assert response.status_code == 200, response.text
                listed[params.get("origin_type", params.get("exclude_origin_type", "default"))] = sorted(
                    item["id"] for item in response.json()["conversations"]
                )
            counts = await client.get("/api/v1/conversations/counts", params={"origin_type": all_origins})
            search = await client.get(
                "/api/v1/conversations/search", params={"q": "ready", "exclude_origin_type": "system_chat"}
            )

            question_set_path = f"/api/v1/evals/question-sets/{question_set_ids[1]}"
            edit = {"name": "Edited", "questions": [{"question": _SEARCH_QUESTION, "expected_answer": "ready"}]}
            question_set_status = {}
            for principal, method in ((teammate, "PUT"), (teammate, "DELETE"), (admin, "PUT")):
                caller["principal"] = principal
                response = await client.request(method, question_set_path, json=edit if method == "PUT" else None)
                question_set_status[(principal.user_id, method)] = response.status_code
            caller["principal"] = teammate
            edited_set = (await client.get(question_set_path)).json()

            caller["principal"] = outsider
            outsider_runs = (await client.get("/api/v1/evals/runs")).json()
            outsider_status = {
                "run": (await client.get(f"/api/v1/evals/runs/{run_id}")).status_code,
                "report": (await client.get(f"/api/v1/evals/runs/{run_id}/report")).status_code,
                "rerun": (
                    await client.post(
                        f"/api/v1/evals/runs/{run_id}/candidate-attempts/{plain_source['id']}/rerun",
                        headers={"Idempotency-Key": f"sharing-outsider-{uuid4().hex}"},
                    )
                ).status_code,
                "question_set": (await client.put(question_set_path, json=edit)).status_code,
                **{
                    conversation_id: (await client.get(f"/api/v1/conversations/{conversation_id}/timeline")).status_code
                    for conversation_id in evaluation_ids
                },
            }
            set_current_tenant(tenant)

        assert launch_budget_actors == {launcher.user_id}
        assert set(llm.budget_actors) == {teammate.user_id}
        assert (launched["owner_user_id"], launched["job_created_by"]) == (launcher.user_id, launcher.user_id)
        assert (rerun["owner_user_id"], rerun["job_created_by"]) == (launcher.user_id, teammate.user_id)
        assert [(item["id"], item["owner_user_id"]) for item in listed_runs if item["id"] == run_id] == [
            (run_id, launcher.user_id)
        ]
        assert (report.status_code, report.json()["run_id"]) == (200, run_id)
        assert timeline_status == {
            (principal.user_id, conversation_id): 200
            for principal in (launcher, teammate)
            for conversation_id in evaluation_ids
        }
        assert sorted(item["id"] for item in evals_route.json()["conversations"]) == evaluation_ids
        assert listed == {
            "default": [control_id],
            "experiment": [],
            all_origins: [control_id],
            "user_chat": [],
        }
        assert counts.json()["all"] == 1
        assert [item["id"] for item in search.json()["conversations"]] == [control_id]
        assert question_set_status == {
            (teammate.user_id, "PUT"): 403,
            (teammate.user_id, "DELETE"): 403,
            (admin.user_id, "PUT"): 200,
        }
        assert (edited_set["name"], edited_set["owner_user_id"]) == ("Edited", launcher.user_id)
        assert (outsider_runs["total"], outsider_runs["runs"]) == (0, [])
        assert outsider_status == dict.fromkeys(outsider_status, 404)

        async with db.async_session_factory() as session:
            stored_run_owner = await session.scalar(
                select(EvaluationRun.owner_user_id).where(EvaluationRun.id == run_id)
            )
            owners = dict(
                (
                    await session.execute(
                        select(Conversation.id, Conversation.owner_user_id).where(Conversation.id.in_(evaluation_ids))
                    )
                ).all()
            )
            grants = (
                await session.execute(
                    select(
                        ConversationGrant.conversation_id, ConversationGrant.grantee_id, ConversationGrant.access_level
                    ).where(
                        ConversationGrant.conversation_id.in_(evaluation_ids), ConversationGrant.revoked_at.is_(None)
                    )
                )
            ).all()
            actors = dict(
                (
                    await session.execute(
                        select(ConversationRun.conversation_id, ConversationRun.user_id).where(
                            ConversationRun.conversation_id.in_(evaluation_ids)
                        )
                    )
                ).all()
            )
            tool_results = (
                await session.execute(
                    select(
                        ConversationPart.conversation_id,
                        ConversationPart.tool_name,
                        ConversationPart.status,
                        ConversationPart.output_data,
                    ).where(
                        ConversationPart.call_id.in_(llm.tool_call_ids), ConversationPart.part_type == "tool_response"
                    )
                )
            ).all()

        assert stored_run_owner == launcher.user_id
        assert owners == dict.fromkeys(evaluation_ids, evaluation_owner)
        readers = {conversation_id: set() for conversation_id in evaluation_ids}
        for conversation_id, grantee_id, access_level in grants:
            readers[conversation_id].add((grantee_id, access_level))
        assert readers == dict.fromkeys(evaluation_ids, {(evaluation_owner, "owner"), ("*", "viewer")})
        # Environment questions run as the persona; the rerun runs as the teammate who asked for it.
        assert actors == {
            conversation_id: (
                persona
                if conversation_id == environment_id
                else teammate.user_id
                if conversation_id in rerun_ids
                else launcher.user_id
            )
            for conversation_id in evaluation_ids
        }
        # Each candidate's live tool reads its own conversation as the acting principal, through the tenant grant.
        tool_reads = {
            conversation_id: (
                tool_name,
                status,
                [output["conversation_id"]]
                if tool_name == "get_current_conversation_link"
                else re.findall(r' id="([^"]+)"', output["result"]),
            )
            for conversation_id, tool_name, status, output in tool_results
        }
        assert tool_reads == {
            environment_id: ("get_current_conversation_link", "completed", [environment_id]),
            **{
                conversation_id: ("search_current_conversation", "completed", [conversation_id])
                for conversation_id in plain_ids
            },
        }
    finally:
        other_tenant_database = _tenant_database_registry.detach_for_testing(other_tenant)
        if other_tenant_database is not None:
            await other_tenant_database.close()
        dropped = await provisioner.deprovision_tenant(other_tenant, force=True, deprovision_s3_bucket=False)
        async with db.async_session_factory() as session, session.begin():
            users = {"users": [launcher.user_id, teammate.user_id]}
            if run_id is not None:
                await session.execute(
                    text(
                        """
                        DELETE FROM conversations
                        WHERE id IN (
                            SELECT candidate.conversation_id
                            FROM evaluation_candidate_attempts AS candidate
                            JOIN evaluation_questions AS question ON question.id = candidate.question_id
                            WHERE question.run_id = :run_id
                            UNION
                            SELECT judge.conversation_id
                            FROM evaluation_judge_attempts AS judge
                            JOIN evaluation_candidate_attempts AS candidate
                              ON candidate.id = judge.candidate_attempt_id
                            JOIN evaluation_questions AS question ON question.id = candidate.question_id
                            WHERE question.run_id = :run_id
                        )
                        """
                    ),
                    {"run_id": run_id},
                )
            await session.execute(
                text("DELETE FROM batch_jobs WHERE created_by_user_id = ANY(CAST(:users AS text[]))"), users
            )
            await session.execute(
                text("DELETE FROM evaluation_runs WHERE owner_user_id = ANY(CAST(:users AS text[]))"), users
            )
            await session.execute(
                text(
                    "DELETE FROM conversations WHERE id IN (SELECT conversation_id FROM conversation_grants "
                    "WHERE grantee_id = ANY(CAST(:users AS text[])))"
                ),
                users,
            )
            await session.execute(
                text("DELETE FROM evaluation_question_sets WHERE owner_user_id = ANY(CAST(:users AS text[]))"), users
            )
        if not dropped.database_dropped:
            raise RuntimeError(f"Disposable evaluation tenant was not dropped: {other_tenant}")


class _SlowProviderLLM(MockLLMService):
    """The provider boundary behind real dispatch admission.

    Every call first reserves its hold in the real Redis budget authority. A candidate asked to answer
    "slowly" never returns, so only cancellation ends it and its uncertain hold is kept; every other call
    answers at once and settles an exact 0.25 USD receipt.
    """

    def __init__(self, markers: tuple[str, ...]) -> None:
        super().__init__()
        self.markers = markers
        self.requests: list[str] = []
        self.interrupted: list[str] = []
        self.attempts: dict[str, str] = {}

    def _label(self, messages) -> tuple[str, bool]:
        user_text = "\n".join(str(message.get("content")) for message in messages if message.get("role") == "user")
        judge = JUDGE_INSTRUCTIONS.splitlines()[0] in user_text
        marker = next(marker for marker in self.markers if marker in user_text)
        return f"{'judge' if judge else 'candidate'}:{marker}", not judge and "slowly" in user_text

    def _get_intelligent_response(self, messages, tools):
        label, _ = self._label(messages)
        if label.startswith("judge:"):
            return json.dumps({"verdict": "pass", "reason": "The answer is 42."}), None
        return "42", None

    async def create_response(self, messages, model, temperature, stream=True, context=None, **kwargs):
        label, slow = self._label(messages)
        self.requests.append(label)
        attempt = await llm.arm_provider_dispatch_accounting(
            tenant_id=get_tenant_id(),
            model="openai/gpt-5.4-mini",
            usage_event_key=uuid4().hex,
            budget_reservations=None,
            price_snapshot=_price_snapshot(),
            charge_plan=replace(
                _local_charge_plan("openai/gpt-5.4-mini"),
                billing_scope_id="local-development",
                credential_version_id="local-development",
            ),
            request_params={"messages": [{"role": "user", "content": label}], "max_tokens": 125000},
            context=context,
        )
        self.attempts[label] = attempt.attempt_id
        if slow:
            # Like the real provider stream, a pending response is raced against the turn's cancellation token.
            try:
                await await_with_cancellation(
                    asyncio.Event().wait(), cancellation_token=context.cancellation_token, call_id=context.call_id
                )
            except OperationCancelled:
                self.interrupted.append(label)
                raise
        await record(attempt)
        return await super().create_response(
            messages=messages, model=model, temperature=temperature, stream=stream, context=context, **kwargs
        )


async def _eventually(condition: Callable[[], object], *, timeout: float = 30) -> None:
    async with asyncio.timeout(timeout):
        while not await condition() if asyncio.iscoroutinefunction(condition) else not condition():
            await asyncio.sleep(0.05)


async def test_cancelled_run_stops_dispatch_keeps_results_and_survives_worker_restart(
    funded_processing_tenant, monkeypatch
) -> None:
    """Fails when cancelling a run lets it keep paying: when a not-yet-started slot is dispatched, an in-flight
    candidate's provider call is not stopped (an eval-environment candidate running as the persona, a chat whose
    conversation is recorded only after the cancel, a chat cancelled by another user of the tenant), completed
    results are lost, a rerun reopens the run, a generic job cancel strands it, or a restarted worker resumes it.
    Holds must end as exactly the ceilings of the calls cancelled mid-flight."""
    from config import settings as config

    context, fence, authority = funded_processing_tenant
    tenant = get_current_tenant()
    # Cancellation delivery and run completion callbacks cross requests through Redis, as deployed.
    if not _CONFIGURED_REDIS_URL:
        pytest.fail("REDIS_URL is required for evaluation cancellation integration tests")
    monkeypatch.setenv("REDIS_URL", _CONFIGURED_REDIS_URL)
    monkeypatch.setattr(config, "REDIS_URL", _CONFIGURED_REDIS_URL)
    await redis_pool.close_shared_redis()
    register_runtime_catalog_modules()
    database = await get_database()
    await bootstrap_tenant(database)
    agent = await database.get_agent_by_name("MainAgent")
    assert agent is not None
    monkeypatch.setattr(evals_endpoint, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr(config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr(evals_endpoint, "EVALUATION_CANDIDATE_CONCURRENCY_LIMIT", 3)
    monkeypatch.setattr(llm.litellm, "token_counter", lambda **_: 1000)
    monkeypatch.setattr(shared_registry, "_agent_registry", DatabaseBackedRegistry(cache_enabled=False))
    provider = _SlowProviderLLM(("Q1", "Q2", "Q3", "Q4", "Q5"))
    ServiceRegistry.register("llm_service", provider)
    owner = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"eval-cancel-{uuid4().hex}"), tenant_name=tenant, runtime_budget_context=context
    )
    app = FastAPI()
    for router in (evals_endpoint.router, cancellation_endpoint.router, batches_endpoint.router):
        app.include_router(router, prefix="/api/v1")
    colleague = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"eval-cancel-colleague-{uuid4().hex}"), tenant_name=tenant
    )
    caller = {"principal": owner}
    app.dependency_overrides[get_current_principal] = lambda: caller["principal"]
    app.dependency_overrides[get_current_user] = lambda: caller["principal"]

    async def process_active_job(run_id: str) -> None:
        run = await EvaluationRunService.get_run(run_id=run_id)
        assert run is not None
        job = await get_status(run.active_job_id)
        assert job is not None
        metadata = parse_metadata_dict(job["metadata"])
        async with tenant_context(tenant):
            await evals_endpoint.process_evaluation_run_job(
                job_id=job["id"],
                request_payload=_request_payload_from_job(job, metadata),
                budget_context=metadata["budget_context"],
                tenant_id=tenant,
                user_id=job["created_by_user_id"],
            )

    def slots(run: dict) -> list[tuple]:
        return [
            (
                attempt["status"],
                attempt["error_category"],
                attempt["candidate_answer"],
                [(judge["status"], judge["verdict"]) for judge in attempt["judge_attempts"]],
            )
            for question in run["questions"]
            for attempt in question["candidate_attempts"]
        ]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        question_set_ids = []
        for eval_environment, questions in (
            (None, ["Q1: what is six times seven?", "Q2: answer slowly, what is six times seven?"]),
            ("core", ["Q3: answer slowly, what is six times seven?", "Q4: what is six times seven?"]),
        ):
            response = await client.post(
                "/api/v1/evals/question-sets",
                json={
                    "name": f"Cancellation {uuid4().hex}",
                    "eval_environment": eval_environment,
                    "questions": [{"question": question, "expected_answer": "42"} for question in questions],
                },
            )
            assert response.status_code == 201, response.text
            question_set_ids.append(response.json()["id"])
        created = await client.post(
            "/api/v1/evals/runs",
            headers={"Idempotency-Key": f"cancel-{uuid4().hex}"},
            json={
                "question_set_ids": question_set_ids,
                "agent_id": agent.id,
                "candidates": [{"model_id": "openai/gpt-5.4-mini", "reasoning": {"mode": "omitted"}}],
            },
        )
        assert created.status_code == 202, created.text
        run_id = created.json()["id"]

        # Page one (Q1-Q3) is claimed. Q1 and its judge finish; Q2 and the environment's Q3 hang at the provider.
        # Q3's conversation is recorded only after the cancel commits, so only its worker can find and stop it.
        record_conversation = EvaluationRunService.record_attempt_conversation_id
        cancel_committed = asyncio.Event()
        q3_attempt_id = created.json()["questions"][2]["candidate_attempts"][0]["id"]

        async def record_q3_after_cancel(**kwargs) -> bool:
            if kwargs["attempt_id"] == q3_attempt_id:
                await cancel_committed.wait()
            return await record_conversation(**kwargs)

        monkeypatch.setattr(EvaluationRunService, "record_attempt_conversation_id", record_q3_after_cancel)
        worker = asyncio.create_task(process_active_job(run_id))

        async def page_in_flight() -> bool:
            run = (await client.get(f"/api/v1/evals/runs/{run_id}")).json()
            q1, q2, _, _ = (question["candidate_attempts"][0] for question in run["questions"])
            return (
                q1["judge_attempts"][0]["status"] == "completed"
                and q2["conversation_id"] is not None
                and sorted(provider.requests) == ["candidate:Q1", "candidate:Q2", "candidate:Q3", "judge:Q1"]
            )

        await _eventually(page_in_flight)
        cancelled = await client.post(f"/api/v1/evals/runs/{run_id}/cancel")
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"
        cancel_committed.set()
        await asyncio.wait_for(worker, timeout=30)

        run = (await client.get(f"/api/v1/evals/runs/{run_id}")).json()
        pass_verdict = {"verdict": "pass", "reason": "The answer is 42."}
        cancelled_chat = ("unknown", "request_cancelled", None, [("not_run", None)])
        assert run["status"] == "cancelled"
        assert slots(run) == [
            ("completed", None, "42", [("completed", pass_verdict)]),
            cancelled_chat,
            cancelled_chat,
            ("not_run", None, None, [("not_run", None)]),
        ]
        # The cancelled chats were stopped at the provider; the unstarted Q4 never reached it.
        assert sorted(provider.interrupted) == ["candidate:Q2", "candidate:Q3"]
        assert Counter(provider.requests) == Counter(["candidate:Q1", "judge:Q1", "candidate:Q2", "candidate:Q3"])

        # Cancelling again returns the same record; every rerun route refuses the final run.
        again = await client.post(f"/api/v1/evals/runs/{run_id}/cancel")
        assert (again.status_code, again.json()) == (200, run)
        q1_attempt, _, _, q4_attempt = (question["candidate_attempts"][0] for question in run["questions"])
        reruns = [
            await client.post(path, headers={"Idempotency-Key": f"cancelled-rerun-{uuid4().hex}"})
            for path in (
                f"/api/v1/evals/runs/{run_id}/candidate-attempts/{q4_attempt['id']}/rerun",
                f"/api/v1/evals/runs/{run_id}/questions/{run['questions'][3]['id']}/rerun",
                f"/api/v1/evals/runs/{run_id}/judge-attempts/{q1_attempt['judge_attempts'][0]['id']}/rerun",
            )
        ]
        assert [response.status_code for response in reruns] == [409, 409, 409]
        assert (await client.get(f"/api/v1/evals/runs/{run_id}")).json() == run

        report = (await client.get(f"/api/v1/evals/runs/{run_id}/report")).json()
        assert (report["status"], report["planned_attempts"], report["eligible_attempts"]) == ("cancelled", 4, 1)
        assert [question["total_cost"]["status"] for question in report["questions"]] == [
            "available",
            "incomplete",
            "incomplete",
            "available",
        ]
        assert report["questions"][3]["total_cost"]["value"] == 0
        assert report["total_cost"]["status"] == "incomplete"
        (candidate_report,) = report["candidates"]
        assert (candidate_report["scored_attempts"], candidate_report["passed_attempts"]) == (1, 1)
        assert (candidate_report["scoring_coverage"]["status"], candidate_report["scoring_coverage"]["value"]) == (
            "available",
            0.25,
        )

        # Second run. The generic job-cancel routes refuse to strand it; then its worker dies with Q5 in flight.
        response = await client.post(
            "/api/v1/evals/question-sets",
            json={
                "name": f"Cancellation restart {uuid4().hex}",
                "questions": [{"question": "Q5: answer slowly, what is six times seven?", "expected_answer": "42"}],
            },
        )
        assert response.status_code == 201, response.text
        created = await client.post(
            "/api/v1/evals/runs",
            headers={"Idempotency-Key": f"cancel-restart-{uuid4().hex}"},
            json={
                "question_set_ids": [response.json()["id"]],
                "agent_id": agent.id,
                "candidates": [{"model_id": "openai/gpt-5.4-mini", "reasoning": {"mode": "omitted"}}],
            },
        )
        assert created.status_code == 202, created.text
        restart_run_id = created.json()["id"]
        restart_job_id = (await EvaluationRunService.get_run(run_id=restart_run_id)).active_job_id
        generic_cancels = [
            await client.post(f"/api/v1/cancel/background-task/{restart_job_id}"),
            await client.post(f"/api/v1/batches/{restart_job_id}/cancel"),
        ]
        assert [response.status_code for response in generic_cancels] == [409, 409]
        assert (await get_status(restart_job_id))["status"] == "queued"
        worker = asyncio.create_task(process_active_job(restart_run_id))

        async def q5_in_flight() -> bool:
            run = (await client.get(f"/api/v1/evals/runs/{restart_run_id}")).json()
            return (
                run["questions"][0]["candidate_attempts"][0]["conversation_id"] is not None
                and "candidate:Q5" in provider.requests
            )

        await _eventually(q5_in_flight)
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
        assert (await get_status(restart_job_id))["status"] == "processing"

        # Another user of the tenant cancels the run; its launcher's chat is still stopped.
        caller["principal"] = colleague
        cancelled = await client.post(f"/api/v1/evals/runs/{restart_run_id}/cancel")
        caller["principal"] = owner
        assert cancelled.status_code == 200, cancelled.text
        assert slots(cancelled.json()) == [("running", None, None, [("not_run", None)])]
        await _eventually(lambda: "candidate:Q5" in provider.interrupted)

        async with database.async_session_factory() as session, session.begin():
            await session.execute(
                text("UPDATE batch_jobs SET lease_expires_at = now() - interval '1 second' WHERE id = :id"),
                {"id": restart_job_id},
            )
        assert await recover_stale_async_jobs(tenant_id=tenant) == 1
        assert (await get_status(restart_job_id))["status"] == "queued"
        await process_active_job(restart_run_id)
        restarted = (await client.get(f"/api/v1/evals/runs/{restart_run_id}")).json()

    assert restarted["status"] == "cancelled"
    assert slots(restarted) == [("unknown", "unknown_outcome", None, [("not_run", None)])]
    assert Counter(provider.requests) == Counter(
        ["candidate:Q1", "judge:Q1", "candidate:Q2", "candidate:Q3", "candidate:Q5"]
    )
    async with database.async_session_factory() as session:
        jobs = (
            await session.execute(
                text(
                    """
                    SELECT run.id, run.active_job_id, job.status, array_agg(item.status ORDER BY item.item_index)
                    FROM evaluation_runs AS run
                    JOIN batch_jobs AS job ON job.metadata->'config'->>'run_id' = run.id
                    JOIN batch_job_items AS item ON item.job_id = job.id
                    WHERE run.id IN (:run_id, :restart_run_id)
                    GROUP BY run.id, run.active_job_id, job.status
                    """
                ),
                {"run_id": run_id, "restart_run_id": restart_run_id},
            )
        ).all()
        evidence = {
            row.attempt_id: (row.phase, row.reserved_ceiling_usd)
            for row in await session.execute(
                text(
                    "SELECT attempt_id::text AS attempt_id, phase, reserved_ceiling_usd "
                    "FROM provider_attempt_evidence WHERE attempt_id::text = ANY(:ids)"
                ),
                {"ids": list(provider.attempts.values())},
            )
        }
    assert sorted(tuple(row) for row in jobs) == sorted(
        [
            (run_id, None, "cancelled", ["completed", "completed", "completed", "cancelled"]),
            (restart_run_id, None, "cancelled", ["cancelled"]),
        ]
    )
    # Answered calls settled; every call cancelled mid-flight keeps its hold, unresolved.
    phases = {label: evidence[attempt_id][0] for label, attempt_id in provider.attempts.items()}
    assert phases == {
        "candidate:Q1": "settled",
        "judge:Q1": "settled",
        "candidate:Q2": "dispatchable",
        "candidate:Q3": "dispatchable",
        "candidate:Q5": "dispatchable",
    }

    def held(*labels: str) -> Decimal:
        return sum((evidence[provider.attempts[label]][1] for label in labels), Decimal(0))

    async with tenant_context(tenant):
        await deliver_funder_events(database.async_session_factory, authority, tenant_id=tenant)
    funder = await authority.read(fence)
    _, owner_settled, owner_held = await UserRedisCounter(authority.redis).read(
        UserCounter(fence.shard, fence.period_start, owner.user_id)
    )
    assert (funder.settled_usd, funder.reserved_usd) == (
        Decimal("0.50"),
        held("candidate:Q2", "candidate:Q3", "candidate:Q5"),
    )
    # Q3 ran as the environment persona, so the owner's own counter holds Q2 and Q5 only.
    assert (owner_settled, owner_held) == (Decimal("0.50"), held("candidate:Q2", "candidate:Q5"))


_ANSWERING_MODEL = "openai/gpt-5.4-mini"
_DROPPED_MODEL = "openai/gpt-5.4-nano"
_REFUSED_MODEL = "openai/gpt-5.4"
# (settled USD, input, output, cached, reasoning tokens) for each call the answering candidate and its judge make.
_CANDIDATE_RECEIPTS = [(Decimal("0.0125"), 1200, 40, 1000, 16), (Decimal("0.0031"), 1500, 20, 1200, 0)]
_JUDGE_RECEIPT = (Decimal("0.0042"), 900, 60, 0, 24)


class _MeteredProviderLLM(MockLLMService):
    """The provider boundary behind real dispatch admission, scripted per candidate model.

    Every call that reaches the provider is admitted and armed in the real dispatch ledger for the conversation
    it runs in. The answering model calls one live tool and then answers, and each of its calls, like each judge
    call, settles its own exact receipt. The dropped model loses its connection after dispatch, so its admission
    hold stays with no charge. The refused model is denied by the user's budget before anything is armed or sent.
    """

    def __init__(self) -> None:
        super().__init__()
        self.settled_calls: Counter[str] = Counter()

    @staticmethod
    def _is_judge(messages) -> bool:
        user_text = "\n".join(str(message.get("content")) for message in messages if message.get("role") == "user")
        return JUDGE_INSTRUCTIONS.splitlines()[0] in user_text

    def _get_intelligent_response(self, messages, tools):
        if self._is_judge(messages):
            return json.dumps({"verdict": "pass", "reason": "The answer matches."}), None
        if any(message.get("role") == "tool" for message in messages):
            return "ready", None
        return None, [
            SimpleNamespace(
                id=f"call_{uuid4().hex}",
                function=SimpleNamespace(name="search_current_conversation", arguments=json.dumps({"query": "ready"})),
            )
        ]

    async def create_chat_completion(self, *args, messages, model, context=None, **kwargs):
        judge = self._is_judge(messages)
        if not judge and model == _REFUSED_MODEL:
            raise llm.UserBudgetExceeded(
                tenant_id=get_tenant_id(), user_id="eval-user", current_spend=Decimal("5"), limit=Decimal("5")
            )
        attempt = await llm.arm_provider_dispatch_accounting(
            tenant_id=get_tenant_id(),
            model=_ANSWERING_MODEL,
            usage_event_key=uuid4().hex,
            budget_reservations=None,
            price_snapshot=_price_snapshot(),
            charge_plan=replace(
                _local_charge_plan(_ANSWERING_MODEL),
                billing_scope_id="local-development",
                credential_version_id="local-development",
            ),
            request_params={"messages": [{"role": "user", "content": "metered"}], "max_tokens": 1000},
            context=context,
        )
        if not judge and model == _DROPPED_MODEL:
            raise httpx.ReadError("connection lost after dispatch")
        label = "judge" if judge else model
        amount, input_tokens, output_tokens, cached_tokens, reasoning_tokens = (
            _JUDGE_RECEIPT if judge else _CANDIDATE_RECEIPTS[self.settled_calls[label]]
        )
        self.settled_calls[label] += 1
        assert await llm.record_llm_usage_event(
            tenant_id=attempt.tenant_id,
            context=context,
            model=_ANSWERING_MODEL,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            cache_write_tokens=0,
            reasoning_tokens=reasoning_tokens,
            success=True,
            total_cost_usd=amount,
            execution_charge=ExecutionCharge(
                source="provider_receipt",
                source_reference=f"receipt:{attempt.usage_event_key}",
                lines=(
                    BillableLineItem(
                        meter="request_total",
                        quantity=Decimal(1),
                        unit="request",
                        unit_size=Decimal(1),
                        unit_price=amount,
                        amount=amount,
                    ),
                ),
                total=amount,
            ),
            installation_id=None,
            billing_scope_id="local-development",
            credential_version_id="local-development",
            provider_dispatch_attempt=attempt,
            usage_event_key=attempt.usage_event_key,
        )
        return await super().create_chat_completion(*args, messages=messages, model=model, context=context, **kwargs)


async def test_run_detail_reports_each_attempts_own_cost_time_tokens_and_tool_calls(
    funded_processing_tenant, monkeypatch
) -> None:
    """Fails when the run detail does not give every candidate and judge attempt its own exact measures from its own
    conversation: settled ledger cost and tokens, root execution time, provider and tool call counts, and run times.
    Catches an unsettled call reported as a cost (or as 0) instead of incomplete with its retained hold, a refusal
    before dispatch reported as anything but a known $0, a judge's spend folded into its candidate, and a query per
    attempt."""
    from config import settings as config

    context, _fence, _authority = funded_processing_tenant
    tenant = get_current_tenant()
    # Run completion callbacks cross requests through Redis, as deployed.
    if not _CONFIGURED_REDIS_URL:
        pytest.fail("REDIS_URL is required for evaluation run integration tests")
    monkeypatch.setenv("REDIS_URL", _CONFIGURED_REDIS_URL)
    monkeypatch.setattr(config, "REDIS_URL", _CONFIGURED_REDIS_URL)
    await redis_pool.close_shared_redis()
    register_runtime_catalog_modules()
    database = await get_database()
    await bootstrap_tenant(database)
    agent = await database.get_agent_by_name("MainAgent")
    assert agent is not None
    monkeypatch.setattr(evals_endpoint, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr(config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr(llm.litellm, "token_counter", lambda **_: 1000)
    # Usage rows land when the outbox is drained below, not from a background task racing the reads.
    monkeypatch.setattr(outbox_service, "schedule_outbox_apply", lambda *_args: None)
    monkeypatch.setattr(llm, "schedule_outbox_apply", lambda *_args: None)
    monkeypatch.setattr(shared_registry, "_agent_registry", DatabaseBackedRegistry(cache_enabled=False))
    ServiceRegistry.register("llm_service", _MeteredProviderLLM())
    owner = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"eval-metrics-{uuid4().hex}"),
        tenant_name=tenant,
        runtime_budget_context=context,
    )
    app = FastAPI()
    app.include_router(evals_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[get_current_principal] = lambda: owner

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        question_set = await client.post(
            "/api/v1/evals/question-sets",
            json={
                "name": f"Attempt metrics {uuid4().hex}",
                "questions": [{"question": _SEARCH_QUESTION, "expected_answer": "ready"}],
            },
        )
        assert question_set.status_code == 201, question_set.text
        created = await client.post(
            "/api/v1/evals/runs",
            headers={"Idempotency-Key": f"metrics-{uuid4().hex}"},
            json={
                "question_set_ids": [question_set.json()["id"]],
                "agent_id": agent.id,
                "candidates": [
                    {"model_id": model_id, "reasoning": {"mode": "omitted"}}
                    for model_id in (_ANSWERING_MODEL, _DROPPED_MODEL, _REFUSED_MODEL)
                ],
            },
        )
        assert created.status_code == 202, created.text
        run_id = created.json()["id"]
        run = await EvaluationRunService.get_run(run_id=run_id)
        assert run is not None
        job = await get_status(run.active_job_id)
        assert job is not None
        metadata = parse_metadata_dict(job["metadata"])
        async with tenant_context(tenant):
            await evals_endpoint.process_evaluation_run_job(
                job_id=job["id"],
                request_payload=_request_payload_from_job(job, metadata),
                budget_context=metadata["budget_context"],
                tenant_id=tenant,
                user_id=job["created_by_user_id"],
            )
        while await drain_outbox(limit=50):
            pass

        assert database.engine is not None
        statements: list[str] = []
        listener = lambda *args: statements.append(args[2])  # noqa: E731
        event.listen(database.engine.sync_engine, "before_cursor_execute", listener)
        try:
            await EvaluationRunService.get_attempt_metrics(run_id)
        finally:
            event.remove(database.engine.sync_engine, "before_cursor_execute", listener)
        detail = (await client.get(f"/api/v1/evals/runs/{run_id}")).json()

    attempts = {attempt["model_id"]: attempt for attempt in detail["questions"][0]["candidate_attempts"]}
    answered, dropped, refused = (attempts[model] for model in (_ANSWERING_MODEL, _DROPPED_MODEL, _REFUSED_MODEL))
    answered_judge, dropped_judge, refused_judge = (
        attempt["judge_attempts"][0] for attempt in (answered, dropped, refused)
    )
    conversation_ids = [answered["conversation_id"], answered_judge["conversation_id"], refused["conversation_id"]]
    async with database.async_session_factory() as session:
        root_runs = {
            row.conversation_id: row
            for row in await session.execute(
                select(
                    ConversationRun.conversation_id,
                    ConversationRun.started_at,
                    ConversationRun.completed_at,
                    ExecutionMetric.duration_ms,
                )
                .join(
                    ExecutionMetric,
                    (ExecutionMetric.conversation_id == ConversationRun.conversation_id)
                    & (ExecutionMetric.call_id == ConversationRun.root_call_id),
                )
                .where(ConversationRun.conversation_id.in_(conversation_ids))
            )
        }
        dropped_hold = await session.scalar(
            text(
                "SELECT reserved_ceiling_usd FROM provider_attempt_evidence "
                "WHERE evidence #>> '{dispatch_evidence,conversation_id}' = :conversation_id AND phase = 'dispatchable'"
            ),
            {"conversation_id": dropped["conversation_id"]},
        )

    def timed(conversation_id: str) -> tuple:
        row = root_runs[conversation_id]
        return (
            ("available", row.duration_ms / 1000),
            row.started_at.isoformat(),
            row.completed_at.isoformat(),
        )

    def measures(attempt: dict) -> tuple:
        metrics = attempt["metrics"]
        tokens = metrics["tokens"]
        return (
            attempt["status"],
            (metrics["cost"]["status"], metrics["cost"]["value"], metrics["cost"]["provenance"]),
            metrics["held_usd"],
            (
                tokens["status"],
                tokens["input"],
                tokens["output"],
                tokens["cached"],
                tokens["reasoning"],
                tokens["total"],
            ),
            (metrics["llm_calls"], metrics["tool_calls"]),
        )

    def timing(attempt: dict) -> tuple:
        metrics = attempt["metrics"]
        return (
            (metrics["execution_time"]["status"], metrics["execution_time"]["value"]),
            metrics["started_at"],
            metrics["completed_at"],
        )

    unsettled = ("incomplete", None, None, None, None, None)
    assert [measures(attempt) for attempt in (answered, answered_judge, dropped, refused)] == [
        ("completed", ("available", 0.0156, "usage_ledger"), None, ("available", 2700, 60, 2200, 16, 2760), (2, 1)),
        ("completed", ("available", 0.0042, "usage_ledger"), None, ("available", 900, 60, 0, 24, 960), (1, 0)),
        ("unknown", ("incomplete", None, "usage_ledger"), str(dropped_hold), unsettled, (1, 0)),
        ("failed", ("available", 0.0, "usage_ledger"), None, ("available", 0, 0, 0, 0, 0), (0, 0)),
    ]
    assert dropped_hold > 0
    assert [timing(attempt) for attempt in (answered, answered_judge)] == [
        timed(answered["conversation_id"]),
        timed(answered_judge["conversation_id"]),
    ]
    # Judges that never ran have no conversation: nothing was sent, so no cost and no time.
    assert [
        (judge["status"], judge["metrics"]["cost"]["value"], judge["metrics"]["execution_time"]["status"])
        for judge in (dropped_judge, refused_judge)
    ] == [("not_run", 0.0, "unavailable"), ("not_run", 0.0, "unavailable")]
    assert len(statements) == 1
