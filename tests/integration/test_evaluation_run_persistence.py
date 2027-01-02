"""PostgreSQL coverage for durable evaluation jobs and attempt reruns."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable
import contextlib
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
import json
import os
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI, HTTPException
import httpx
from httpx import ASGITransport, AsyncClient
import litellm
import pytest
from sqlalchemy import delete, event, select, text

from agentflow_core import outbox_service
from agentflow_core.agent_catalog import shared_registry
from agentflow_core.app.agent_start_service import _error_info
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.asgi import app as main_app
from agentflow_core.app.endpoints import (
    batches as batches_endpoint,
    cancellation as cancellation_endpoint,
    conversations as conversations_endpoint,
    eval_question_set_routes,
    evals as evals_endpoint,
)
from agentflow_core.app.eval_improvement import ApplicationEvalImprovement
from agentflow_core.app.middleware.auth import get_current_principal, get_current_user
from agentflow_core.batch import job_items, job_store
from agentflow_core.batch.async_job_recovery import recover_stale_async_jobs
from agentflow_core.batch.job_store import get_status, mark_completed, mark_processing, save_results
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.budget import funder_runtime, provider_dispatch_attempt as dispatch_attempts
from agentflow_core.budget.errors import BudgetLimitReached, UserBudgetLimitReached
from agentflow_core.budget.funder_delivery import deliver_funder_events
from agentflow_core.budget.funder_policy_changes import (
    deliver_funder_policy_change,
    prepare_funder_policy_change_in_session,
)
from agentflow_core.budget.provider_dispatch_attempt import ProviderDispatchAttempt, record_provider_dispatch_unknown
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.budget.run_budget import RunCounter, RunRedisCounter
from agentflow_core.budget.user_redis import UserCounter, UserRedisCounter
from agentflow_core.cancellation import OperationCancelled, await_with_cancellation
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.context.tool_context import current_auth_principal, get_tenant_id
from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.database.base import CONVERSATION_ORIGIN_TYPES
from agentflow_core.database.connection import (
    _tenant_database_registry,
    close_database,
    get_current_tenant,
    get_database,
    parse_database_url,
    set_current_tenant,
    tenant_context,
)
from agentflow_core.database.errors import DatabaseBusyError
from agentflow_core.database.job_control.job_claim import BatchJobClaimLost
from agentflow_core.database.migration_models import (
    Agent,
    Conversation,
    ConversationGrant,
    ConversationPart,
    ConversationRun,
    EvaluationRun,
    ExecutionMetric,
)
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.evals import run_job
from agentflow_core.evals.context import EvalChatContext
from agentflow_core.evals.datasets import EvaluationQuestionInput, QuestionTurn
from agentflow_core.evals.environment_registry import EvalEnvironmentRegistry
from agentflow_core.evals.improvement import auto_launch_spend, launch_idempotency_key
from agentflow_core.evals.judge_input import JUDGE_INSTRUCTIONS
from agentflow_core.evals.outcomes import EvaluationCandidateAttemptUpdate, EvaluationJudgeAttemptUpdate
from agentflow_core.evals.question_set_persistence import EvaluationQuestionSetInput
from agentflow_core.evals.question_sets import packaged_question_set_page
from agentflow_core.evals.run_models import EvaluationModelConfig
from agentflow_core.evals.run_requests import EvaluationCandidateCreateRequest, EvaluationRunCreateRequest
from agentflow_core.evaluation_runs import evaluation_run_service, reports as run_reports
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.identity.principal import EVALUATION_SERVICE_IDENTITY, AuthenticatedPrincipal
from agentflow_core.job_control.job_metadata import parse_metadata_dict
from agentflow_core.llm import litellm_service as llm
from agentflow_core.llm.billing import dispatch_admission, usage_recording
from agentflow_core.llm.billing.dispatch_admission import _budget_context_for_provider_attempt
from agentflow_core.llm.providers import litellm_transport
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.outbox_service import drain_outbox
from agentflow_core.plugins.budget_context import BudgetSubject
from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service
from agentflow_core.usage_contracts.execution_charges import BillableLineItem, ExecutionCharge
from agentflow_core.utils import redis_pool
from agentflow_core.utils.service_registry import ServiceRegistry
from agentflow_core.workers.batch_worker import _request_payload_from_job
from tests.component.llm.test_litellm_service_core import _local_charge_plan
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.provider_prices import captured_chat_price_snapshot
from tests.fixtures.session_database import clone_migrated_tenant
from tests.fixtures.tenant_model_policy import clear_default_council_models, use_platform_provider_keys
from tests.integration.test_durable_attempt_evidence import record
from tests.utils.mock_services import MockLLMService

_JUDGE = EvaluationModelConfig(model_id="openai/gpt-5.4-mini", reasoning=ReasoningConfig())

_CONFIGURED_REDIS_URL = os.getenv("REDIS_URL")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


@pytest.fixture
def seeded_worker_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """These workers use test-owned catalogs without application startup or system agent sync."""
    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", SimpleNamespace(ensure_tenant_ready=AsyncMock()))


@pytest.fixture(autouse=True)
def platform_keys_for_evaluated_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The installation holds platform keys for every provider these runs evaluate; no provider is called."""
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "XAI_API_KEY")


async def test_individual_question_save_is_authorized_atomic_and_revision_checked(monkeypatch) -> None:
    tenant = os.environ["TENANT"]
    owner = authenticated_principal_fixture(user_id=canonical_test_user_id("question-author"), tenant_name=tenant)
    member = authenticated_principal_fixture(user_id=canonical_test_user_id("question-reader"), tenant_name=tenant)
    caller = {"principal": owner}
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(evals_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[get_current_principal] = lambda: caller["principal"]
    sets = "/api/v1/evals/question-sets"
    first = {"turns": [{"question": "Who approves exceptions?", "expected_answer": "The support lead."}]}
    sibling = {"turns": [{"question": "Where is the checklist?", "expected_answer": "In the handbook."}]}
    edited = {
        "scenario_id": "approval-check",
        "turns": [{"question": "Who approves exceptions?", "expected_answer": "The policy owner."}],
    }
    extra = {"turns": [{"question": "When should we review it?", "expected_answer": "Before the next shift."}]}
    async with tenant_context(tenant), AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(sets, json={"name": "Support policy checks", "questions": [first, sibling]})
        other = await client.post(sets, json={"name": "Another question set", "questions": [first]})
        assert created.status_code == other.status_code == 201
        initial, other_set = created.json(), other.json()
        path, other_path = f"{sets}/{initial['id']}", f"{sets}/{other_set['id']}"
        first_id, sibling_id = initial["question_item_ids"]
        question_path = f"{path}/questions/{first_id}"
        revision = initial["updated_at"]
        edit = {"expected_updated_at": revision, "create": False, "question": edited}
        try:
            caller["principal"] = member
            denied = await client.put(question_path, json=edit)
            assert denied.status_code == 403
            assert denied.json()["detail"] == "Only a question set's creator or a tenant admin may change it."
            caller["principal"] = owner

            for invalid in ("0001-01-01T00:00:00+01:00", "2026-11-25T12:00:00+00:60", "2026-11-25T12:00:00.1234567"):
                rejected = await client.put(question_path, json={**edit, "expected_updated_at": invalid})
                assert rejected.status_code == 422
                assert rejected.json()["detail"][0]["loc"] == ["body", "expected_updated_at"]
            assert (await client.get(path)).json() == initial

            monkeypatch.setattr(evaluation_run_service, "utc_now_aware", lambda: datetime.fromisoformat(revision))
            updated = await client.put(question_path, json=edit)
            assert updated.status_code == 200, updated.text
            accepted = updated.json()
            assert datetime.fromisoformat(accepted["updated_at"]) > datetime.fromisoformat(revision)
            assert accepted["question_item_ids"] == [first_id, sibling_id]
            assert accepted["questions"][0]["turns"][0]["expected_answer"] == "The policy owner."
            assert accepted["questions"][1] == initial["questions"][1]

            stale_replace = {"expected_updated_at": revision, "name": initial["name"], "questions": [first, sibling]}
            for stale in (await client.put(question_path, json=edit), await client.put(path, json=stale_replace)):
                assert stale.status_code == 409
                assert stale.json()["detail"] == "The question set changed. Reload it before saving."

            for item_id, create, question, detail in (
                (first_id, True, edited, "The question is no longer at the expected saved version."),
                (
                    f"question_set_item_{uuid4().hex}",
                    False,
                    extra,
                    "The question is no longer at the expected saved version.",
                ),
                (
                    f"question_set_item_{uuid4().hex}",
                    True,
                    {**extra, "scenario_id": edited["scenario_id"]},
                    "A question in this set already has that scenario ID.",
                ),
            ):
                rejected = await client.put(
                    f"{path}/questions/{item_id}",
                    json={"expected_updated_at": accepted["updated_at"], "create": create, "question": question},
                )
                assert rejected.status_code == 409, rejected.text
                assert rejected.json()["detail"] == detail
                assert (await client.get(path)).json() == accepted

            collision = await client.put(
                f"{other_path}/questions/{first_id}",
                json={"expected_updated_at": other_set["updated_at"], "create": True, "question": extra},
            )
            assert collision.status_code == 409
            assert collision.json()["detail"] == "The requested question ID is already in use."
            assert (await client.get(other_path)).json() == other_set

            append_id = f"question_set_item_{uuid4().hex}"
            append = {
                "expected_updated_at": accepted["updated_at"],
                "create": True,
                "question": {**extra, "eval_environment": "demo"},
            }
            append_path = f"{path}/questions/{append_id}"
            registry = EvalEnvironmentRegistry()
            with monkeypatch.context() as isolated_registry:
                isolated_registry.setattr(eval_question_set_routes, "eval_environment_registry", registry)
                concurrent = await asyncio.gather(
                    client.put(append_path, json=append), client.put(append_path, json=append)
                )
            assert sorted(result.status_code for result in concurrent) == [200, 409]
            actual = (await client.get(path)).json()
            assert actual == next(result.json() for result in concurrent if result.status_code == 200)
            assert actual["questions"][:2] == accepted["questions"]
            assert actual["question_item_ids"] == [first_id, sibling_id, append_id]
            assert actual["questions"][2]["turns"][0]["question"] == extra["turns"][0]["question"]
            assert actual["questions"][2]["eval_environment"] == "demo"

            replace = EvaluationRunService.replace_question_set

            async def replace_then_edit(**kwargs):
                replaced = await replace(**kwargs)
                assert replaced is not None
                await EvaluationRunService.save_question_set_item(
                    question_set_id=replaced.id,
                    item_id=replaced.questions[0].id,
                    expected_updated_at=replaced.updated_at,
                    question=EvaluationQuestionInput.model_validate(edited),
                    create=False,
                )
                return replaced

            monkeypatch.setattr(EvaluationRunService, "replace_question_set", staticmethod(replace_then_edit))
            response = await client.put(path, json={**stale_replace, "expected_updated_at": actual["updated_at"]})
            assert response.status_code == 200, response.text
            replacement = response.json()
            assert replacement["questions"] == initial["questions"]
            latest = (await client.get(path)).json()
            assert latest["questions"] == accepted["questions"]
            assert latest["updated_at"] != replacement["updated_at"]
        finally:
            await EvaluationRunService.delete_question_set(question_set_id=initial["id"])
            await EvaluationRunService.delete_question_set(question_set_id=other_set["id"])


async def test_evaluation_run_queues_matrix_and_reruns_single_attempts(processing_tenant) -> None:
    database = await get_database()
    owner_user_id = canonical_test_user_id(f"eval-run-{uuid4().hex}")
    principal = authenticated_principal_fixture(user_id=owner_user_id, tenant_name=processing_tenant)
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
                eval_environment="demo",
                questions=[
                    EvaluationQuestionInput(
                        scenario_id="release-change",
                        eval_environment="generic",
                        turns=[
                            QuestionTurn(
                                turn_id="read-release",
                                question="What changed?",
                                expected_answer="The release changed.",
                                required_tool_calls=["read_document"],
                                forbidden_tool_calls=["send_email"],
                            )
                        ],
                    ),
                    EvaluationQuestionInput(
                        turns=[QuestionTurn(question="What is next?", expected_answer="Review the new flow.")]
                    ),
                ],
            ),
        )
        create_args = {
            "name": "Support baseline",
            "question_set_ids": [question_set_id],
            "agent_id": "agent-a",
            "candidates": [
                EvaluationModelConfig(
                    model_id="openai/gpt-5.4-mini",
                    reasoning=ReasoningConfig(mode="effort", effort="low"),
                ),
                EvaluationModelConfig(
                    model_id="openai/gpt-5.4",
                    reasoning=ReasoningConfig(mode="effort", effort="high"),
                ),
            ],
            "judge_agent_id": "judge-agent",
            "judge": _JUDGE,
            "execution_principal": principal,
            "idempotency_key": "create-once",
        }
        run_id = await EvaluationRunService.create_run(**create_args)
        assert await EvaluationRunService.create_run(**create_args) == run_id
        run = await EvaluationRunService.get_run(run_id=run_id)

        assert run is not None
        assert run.status == "queued"
        assert run.name == "Support baseline"
        with pytest.raises(ValueError, match="different"):
            await EvaluationRunService.create_run(**{**create_args, "name": "Changed name"})
        assert [question.turns for question in run.questions] == [
            [
                {
                    "turn_id": "read-release",
                    "question": "What changed?",
                    "expected_answer": "The release changed.",
                    "required_tool_calls": ["read_document"],
                    "forbidden_tool_calls": ["send_email"],
                }
            ],
            [{"question": "What is next?", "expected_answer": "Review the new flow."}],
        ]
        assert [(question.scenario_id, question.eval_environment) for question in run.questions] == [
            ("release-change", "generic"),
            (None, "demo"),
        ]
        original_snapshot = [
            (question.scenario_id, question.eval_environment, question.turns) for question in run.questions
        ]
        saved = await EvaluationRunService.get_question_set(question_set_id=question_set_id)
        assert saved is not None
        assert saved.questions[0].scenario_id == "release-change"
        assert saved.questions[0].eval_environment == "generic"
        assert saved.questions[0].turns == run.questions[0].turns
        assert await EvaluationRunService.replace_question_set(
            question_set_id=question_set_id,
            question_set=EvaluationQuestionSetInput(
                name="Edited release review",
                eval_environment="generic",
                questions=[
                    EvaluationQuestionInput(
                        scenario_id="new-scenario",
                        turns=[QuestionTurn(question="Edited?", expected_answer="Yes.")],
                    ),
                    EvaluationQuestionInput(turns=[QuestionTurn(question="Next?", expected_answer="Review.")]),
                ],
            ),
        )
        edited = await EvaluationRunService.get_question_set(question_set_id=question_set_id)
        assert edited is not None
        assert edited.eval_environment == "generic"
        assert edited.questions[0].scenario_id == "new-scenario"
        frozen = await EvaluationRunService.get_run(run_id=run_id)
        assert frozen is not None
        assert [
            (question.scenario_id, question.eval_environment, question.turns) for question in frozen.questions
        ] == original_snapshot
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
                turn_verdicts=[{"turn": 1, "verdict": "pass", "reason": "The expected behavior was observed."}],
            ),
        )
        persisted_result = await EvaluationRunService.get_run(run_id=run_id)
        assert persisted_result is not None
        persisted_question = persisted_result.questions[0]
        persisted_candidate_attempt = next(
            attempt for attempt in persisted_question.candidate_attempts if attempt.id == successful_candidate.id
        )
        assert persisted_question.turns == original_snapshot[0][2]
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
        async with tenant_context(principal.tenant_name):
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
                outcome=EvaluationCandidateAttemptUpdate(attempt_id=rerun_source.id, status="failed", failed_turn=1),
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
                    failed_turn=1,
                ),
            )
        completed_run = await EvaluationRunService.get_run(run_id=run_id)
        assert completed_run is not None and completed_run.status == "failed"
        assert completed_run.questions[0].candidate_attempts[1].judge_attempts[0].status == "not_run"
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
                failed_turn=1,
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
                turn_verdicts=[{"turn": 1, "verdict": "pass", "reason": "The rerun passed."}],
            ),
        )
        await save_results(
            judge_rerun_ownership,
            [{"index": 0, "success": True, "result": None, "error": None}],
        )
        assert await mark_completed(judge_rerun_ownership)

        final = await EvaluationRunService.get_run(run_id=run_id)
        assert final is not None and final.status == "failed"
        assert len(final.questions[0].candidate_attempts) == 3
        assert len(final.questions[0].candidate_attempts[0].judge_attempts) == 2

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
        assert candidate_report.tokens.value == 700
        assert candidate_report.latency.value == pytest.approx(2)
        assert report.total_cost.status == "incomplete"
        assert report.total_cost.value is None
        # Every root execution of the measured conversations counts; the unknown rerun stays out of the total.
        total_time = report.total_execution_time
        assert (total_time.status, total_time.value, total_time.covered_attempts, total_time.total_attempts) == (
            "partial",
            12.1,
            10,
            11,
        )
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

        cancellation_run_id = await EvaluationRunService.create_run(
            question_set_ids=[question_set_id],
            agent_id="agent-a",
            candidates=[EvaluationModelConfig(model_id="openai/gpt-5.4-mini", reasoning=ReasoningConfig())],
            judge_agent_id="judge-agent",
            judge=_JUDGE,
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


async def _admitted_attempt(tenant: str, conversation_id: str, budget_context) -> ProviderDispatchAttempt:
    """Real funder admission; the attempt records the conversation production passes in its context."""
    attempt = await dispatch_admission.arm_provider_dispatch_accounting(
        tenant_id=tenant,
        model="openai/gpt-5.4-mini",
        usage_event_key=uuid4().hex,
        price_snapshot=captured_chat_price_snapshot(),
        # Settled by _settle, which reports the local-development billing scope.
        charge_plan=replace(
            _local_charge_plan("openai/gpt-5.4-mini"),
            billing_scope_id="local-development",
            credential_version_id="local-development",
        ),
        request_params={"messages": [{"role": "user", "content": "hello"}], "max_tokens": 100},
        context=LLMUsageContext(conversation_id=conversation_id, budget_context=budget_context),
    )
    assert attempt is not None
    return attempt


async def _settle(attempt: ProviderDispatchAttempt, conversation_id: str, amount: str) -> None:
    """Record the provider's exact receipt; the usage row lands when the outbox is drained."""
    total = Decimal(amount)
    assert await usage_recording.record_llm_usage_event(
        tenant_id=attempt.tenant_id,
        context=LLMUsageContext(conversation_id=conversation_id),
        model="openai/gpt-5.4-mini",
        input_tokens=40,
        output_tokens=8,
        cached_tokens=0,
        cache_write_tokens=0,
        success=True,
        total_cost_usd=total,
        execution_charge=ExecutionCharge(
            source="provider_receipt",
            source_reference=f"receipt:{attempt.usage_event_key}",
            lines=(
                BillableLineItem(
                    meter="request_total",
                    quantity=Decimal(1),
                    unit="request",
                    unit_size=Decimal(1),
                    unit_price=total,
                    amount=total,
                ),
            ),
            total=total,
        ),
        installation_id=None,
        billing_scope_id="local-development",
        credential_version_id="local-development",
        provider_dispatch_attempt=attempt,
        usage_event_key=attempt.usage_event_key,
    )


async def _deliver_usage() -> None:
    while await drain_outbox(limit=50):
        pass


async def test_evaluation_report_cost_is_the_settled_usage_ledger(
    processing_tenant: str,
    funded_processing_tenant,
    monkeypatch,
) -> None:
    """Report cost comes from settled ``llm_usage_events`` rows, never from execution metrics.

    Catches the report summing in-memory ``execution_metrics.total_cost`` (audit C4): a
    provider call whose stream broke keeps its hold as an ``unknown`` attempt while the
    candidate still answers, and a charge that settles later has not reached the ledger
    yet. Either way no total may include that attempt (audit C1): the candidate's cost is
    incomplete and question, run and run-list cost are partial over the judge's settled charge.
    Once the ledger holds every charge they must sum it to the cent.
    Every attempt passes real funder admission, and its conversation link is the one
    production dispatch evidence records.
    """
    from tests.integration.test_durable_attempt_evidence import defer_usage_projection

    defer_usage_projection(monkeypatch)
    budget_context, _fence, _authority = funded_processing_tenant
    monkeypatch.setattr(outbox_service, "schedule_outbox_apply", lambda *_args: None)
    monkeypatch.setattr(usage_recording, "schedule_outbox_apply", lambda *_args: None)
    database = await get_database()
    owner_user_id = canonical_test_user_id(f"eval-report-{uuid4().hex}")
    principal = authenticated_principal_fixture(user_id=owner_user_id, tenant_name=processing_tenant)
    candidate_conversation, judge_conversation = f"conv_{uuid4().hex[:12]}", f"conv_{uuid4().hex[:12]}"

    question_set_id = await EvaluationRunService.create_question_set(
        owner_user_id=owner_user_id,
        question_set=EvaluationQuestionSetInput(
            name="Report totals",
            questions=[EvaluationQuestionInput(turns=[QuestionTurn(question="Add two numbers", expected_answer="4")])],
        ),
    )
    run_id = await EvaluationRunService.create_run(
        question_set_ids=[question_set_id],
        agent_id="agent-a",
        candidates=[EvaluationModelConfig(model_id="openai/gpt-5.4-mini", reasoning=ReasoningConfig())],
        judge_agent_id="judge-agent",
        judge=_JUDGE,
        execution_principal=principal,
        idempotency_key="report-total-once",
    )
    run = await EvaluationRunService.get_run(run_id=run_id)
    assert run is not None and run.active_job_id
    ownership = await mark_processing(run.active_job_id)
    assert ownership is not None
    candidate = run.questions[0].candidate_attempts[0]
    judge = candidate.judge_attempts[0]
    async with database.async_session_factory() as session, session.begin():
        for conversation_id, origin_id in ((candidate_conversation, candidate.id), (judge_conversation, judge.id)):
            session.add(
                Conversation(
                    id=conversation_id,
                    owner_user_id=owner_user_id,
                    title="Evaluation",
                    extra_metadata={},
                    origin_type="experiment",
                    origin_id=origin_id,
                )
            )

    assert await EvaluationRunService.start_candidate_attempt(
        run_id=run_id, ownership=ownership, attempt_id=candidate.id
    )
    answered = await _admitted_attempt(processing_tenant, candidate_conversation, budget_context)
    await _settle(answered, candidate_conversation, "0.1234")
    broken_stream = await _admitted_attempt(processing_tenant, candidate_conversation, budget_context)
    await dispatch_attempts.record_provider_dispatch_unknown(broken_stream, reason="stream_interrupted")
    await EvaluationRunService.record_candidate_attempt(
        run_id=run_id,
        ownership=ownership,
        outcome=EvaluationCandidateAttemptUpdate(
            attempt_id=candidate.id, status="completed", conversation_id=candidate_conversation, candidate_answer="4"
        ),
    )
    assert await EvaluationRunService.start_judge_attempt(run_id=run_id, ownership=ownership, judge_attempt_id=judge.id)
    await _settle(
        await _admitted_attempt(processing_tenant, judge_conversation, budget_context), judge_conversation, "0.0305"
    )
    await EvaluationRunService.record_judge_attempt(
        run_id=run_id,
        ownership=ownership,
        outcome=EvaluationJudgeAttemptUpdate(
            judge_attempt_id=judge.id,
            status="completed",
            conversation_id=judge_conversation,
            verdict={"verdict": "pass", "reason": "The expected response was produced."},
            turn_verdicts=[{"turn": 1, "verdict": "pass", "reason": "The expected response was produced."}],
        ),
    )
    async with database.async_session_factory() as session, session.begin():
        for conversation_id, tokens, duration_ms in [
            (candidate_conversation, 120, 1_250),
            (judge_conversation, 30, 400),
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
                    # The in-memory metric only ever saw the calls that completed.
                    ExecutionMetric(
                        id=f"metric_{uuid4().hex}",
                        call_id=call_id,
                        conversation_id=conversation_id,
                        execution_type="agent",
                        total_cost=0.1234 if conversation_id == candidate_conversation else 0.0305,
                        total_tokens=tokens,
                        duration_ms=duration_ms,
                        success=True,
                    ),
                ]
            )
    await save_results(ownership, [{"index": 0, "success": True, "result": None, "error": None}])
    assert await mark_completed(ownership)

    async def costs() -> tuple:
        report = (await EvaluationRunService.get_reports([await EvaluationRunService.get_run(run_id=run_id)]))[run_id]
        listed_runs, _total = await EvaluationRunService.list_runs(limit=50)
        (listed,) = [item for item in listed_runs if item.id == run_id]
        return tuple(
            (metric.status, metric.value, metric.denominator, metric.covered_attempts, metric.total_attempts)
            for metric in (
                report.candidates[0].cost,
                report.questions[0].total_cost,
                report.total_cost,
                listed.total_cost,
            )
        )

    # The candidate's only attempt is unsettled, so nothing is known about its spend; question, run and run list
    # total the judge's exact charge alone and count the candidate as not settled.
    unsettled = ("incomplete", None, 0, 0, 1), *[("partial", 0.0305, 1, 1, 2)] * 3
    await _deliver_usage()
    assert await costs() == unsettled

    # Recovery later reads the interrupted call's usage from the provider; until
    # that settlement is delivered to the ledger the spend is still not known.
    await _settle(broken_stream, candidate_conversation, "0.0101")
    assert await costs() == unsettled

    await _deliver_usage()
    assert await costs() == (("available", 0.1335, 1, 1, 1), *[("available", 0.164, 2, 2, 2)] * 3)
    report = (await EvaluationRunService.get_reports([await EvaluationRunService.get_run(run_id=run_id)]))[run_id]
    assert (report.total_execution_time.value, report.total_execution_time.provenance) == (1.65, "execution_metrics")
    assert (report.candidates[0].tokens.value, report.candidates[0].tokens.provenance) == (120, "execution_metrics")


async def test_evaluation_runs_list_query_count_is_constant_as_attempts_grow(processing_tenant) -> None:
    database = await get_database()
    owner_user_id = canonical_test_user_id(f"eval-list-{uuid4().hex}")
    principal = authenticated_principal_fixture(user_id=owner_user_id, tenant_name=processing_tenant)
    question_set_id: str | None = None
    job_ids: list[str] = []
    run_ids: list[str] = []
    listener_installed = False
    query_count = 0
    statements: list[str] = []

    def count_queries(connection, cursor, statement, parameters, context, executemany) -> None:  # noqa: ARG001
        nonlocal query_count
        query_count += 1
        statements.append(statement)

    try:
        # The list is tenant-wide, so rows other tests left in this tenant stay in the total.
        _, runs_before = await EvaluationRunService.list_runs(limit=1)
        question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=owner_user_id,
            question_set=EvaluationQuestionSetInput(
                name="List scaling",
                questions=[
                    EvaluationQuestionInput(
                        turns=[QuestionTurn(question="What changed?", expected_answer="The answer changed.")]
                    )
                ],
            ),
        )
        for index, model_ids in enumerate(
            (["openai/gpt-5.4-mini"], ["openai/gpt-5.4-mini", "openai/gpt-5.4", "openai/gpt-5.4-nano"])
        ):
            run_id = await EvaluationRunService.create_run(
                question_set_ids=[question_set_id],
                agent_id="agent-a",
                candidates=[
                    EvaluationModelConfig(model_id=model_id, reasoning=ReasoningConfig()) for model_id in model_ids
                ],
                judge_agent_id="judge-agent",
                judge=_JUDGE,
                execution_principal=principal,
                idempotency_key=f"list-scaling-{index}",
                source_evaluation={"session_id": "lab-list-proof", "scope": "question_set"},
            )
            run_ids.append(run_id)
            run = await EvaluationRunService.get_run(run_id=run_id)
            assert run is not None and run.active_job_id
            job_ids.append(run.active_job_id)

            # A failed or pending attempt must not make progress look completed.
            statuses = ["completed"] if index == 0 else ["completed", "failed", "pending"]
            async with database.async_session_factory() as session, session.begin():
                for attempt, status in zip(run.questions[0].candidate_attempts, statuses, strict=True):
                    await session.execute(
                        text("UPDATE evaluation_candidate_attempts SET status = :status WHERE id = :id"),
                        {"status": status, "id": attempt.id},
                    )

        assert database.engine is not None
        event.listen(database.engine.sync_engine, "before_cursor_execute", count_queries)
        listener_installed = True
        await EvaluationRunService.list_runs(limit=1)
        assert query_count == 3
        # A materialized attempts CTE hides the attempt tables' statistics from the ledger lookups, and the planner
        # then scans the tenant's whole ledger.
        assert sum("WITH evaluation_attempts AS NOT MATERIALIZED" in statement for statement in statements) == 1
        query_count = 0
        runs, total = await EvaluationRunService.list_runs(limit=50)

        assert total == runs_before + 2
        assert [(run.created_at, run.id) for run in runs] == sorted(
            ((run.created_at, run.id) for run in runs), reverse=True
        )
        assert {
            run.id: (run.owner_user_id, run.candidate_attempt_count, run.completed_candidate_attempt_count)
            for run in runs[:2]
        } == {
            run_ids[0]: (owner_user_id, 1, 1),
            run_ids[1]: (owner_user_id, 3, 1),
        }
        assert all(
            run.source_evaluation == {"session_id": "lab-list-proof", "scope": "question_set"}
            for run in runs
            if run.id in run_ids
        )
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


async def test_ledger_conversation_lookups_have_planner_statistics_on_the_indexed_expression() -> None:
    """Fails when the ledger's conversation key has no planner statistics, or they cover another expression than its
    index: the partial index keeps none of its own, so every evaluation measures query is then estimated from
    defaults and scans the tenant's whole ledger."""
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    try:
        async with database.async_session_factory() as session:
            statistics_expressions, index_expression = (
                await session.execute(
                    text(
                        "SELECT pg_get_statisticsobjdef_expressions(s.oid), pg_get_indexdef(i.indexrelid, 1, true) "
                        "FROM pg_statistic_ext s, pg_index i "
                        "WHERE s.stxname = 'provider_attempt_conversation_stats' "
                        "AND i.indexrelid = 'provider_attempt_conversation_idx'::regclass"
                    )
                )
            ).one()
    finally:
        await database.close()
    assert statistics_expressions == [index_expression]


async def test_evaluation_failure_updates_job_items_and_run_atomically(processing_tenant) -> None:
    database = await get_database()
    owner_user_id = canonical_test_user_id(f"eval-fail-{uuid4().hex}")
    principal = authenticated_principal_fixture(user_id=owner_user_id, tenant_name=processing_tenant)
    question_set_id: str | None = None
    run_id: str | None = None
    job_id: str | None = None

    try:
        question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=owner_user_id,
            question_set=EvaluationQuestionSetInput(
                name="Failure accounting",
                questions=[EvaluationQuestionInput(turns=[QuestionTurn(question="Test?", expected_answer="Yes.")])],
            ),
        )
        run_id = await EvaluationRunService.create_run(
            question_set_ids=[question_set_id],
            agent_id="agent-a",
            candidates=[EvaluationModelConfig(model_id="openai/gpt-5.4-mini", reasoning=ReasoningConfig())],
            judge_agent_id="judge-agent",
            judge=_JUDGE,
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


async def test_recovered_run_marks_interrupted_judge_unknown_without_redispatch(processing_tenant, monkeypatch) -> None:
    database = await get_database()
    owner_user_id = canonical_test_user_id(f"eval-recovery-{uuid4().hex}")
    principal = authenticated_principal_fixture(user_id=owner_user_id, tenant_name=processing_tenant)
    question_set_id: str | None = None
    run_id: str | None = None
    job_id: str | None = None
    conversation_ids: list[str] = []

    try:
        question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=owner_user_id,
            question_set=EvaluationQuestionSetInput(
                name="Interrupted judge recovery",
                questions=[
                    EvaluationQuestionInput(turns=[QuestionTurn(question="What is the answer?", expected_answer="42")])
                ],
            ),
        )
        run_id = await EvaluationRunService.create_run(
            question_set_ids=[question_set_id],
            agent_id="agent-a",
            candidates=[EvaluationModelConfig(model_id="openai/gpt-5.4-mini", reasoning=ReasoningConfig())],
            judge_agent_id="judge-agent",
            judge=_JUDGE,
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
        async with tenant_context(principal.tenant_name):
            assert await recover_stale_async_jobs(tenant_id=principal.tenant_name) == 1

        recovered_ownership = await mark_processing(job_id)
        assert recovered_ownership is not None
        provider_chat = AsyncMock()
        monkeypatch.setattr(
            evals_endpoint,
            "existing_chat_response_payload",
            AsyncMock(return_value={"assistant_message": "42", "run_status": "completed"}),
        )
        monkeypatch.setattr(evals_endpoint, "execute_agent_chat", provider_chat)

        await evals_endpoint.execute_evaluation_run(
            run_id=run_id,
            current_user=principal,
            pending_items=await job_store.get_pending_items(job_id, limit=4),
            ownership=recovered_ownership,
        )
        assert await mark_completed(recovered_ownership)
        provider_chat.assert_not_awaited()

        persisted = await EvaluationRunService.get_run(run_id=run_id)
        assert persisted is not None and persisted.status == "failed"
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


@pytest.mark.usefixtures("seeded_worker_registry")
async def test_controlled_failures_stay_distinct_through_api_worker_report_and_reruns(
    processing_tenant: str,
    funded_processing_tenant,
    monkeypatch,
) -> None:
    """One small run crosses the API, the durable worker, PostgreSQL, and the report.

    Catches a failure in one question/model slot being collapsed into a generic
    failure, reported as known zero cost, stopping its siblings, or counted as a
    wrong answer; and a rerun rewriting earlier attempts instead of appending one.
    Only the ordinary chat call is scripted. Its terminal state is persisted with
    the production ``_error_info`` shape. Both budget refusals and every provider
    dispatch go through the real funder admission call: a request larger than the
    cap, an absent budget authority, and admitted requests whose provider outcome
    was never settled. Each answer settles an exact provider charge through the
    usage outbox; the report must sum those charges and count the refused dispatch
    as a known zero.
    """
    budget_context, fence, authority = funded_processing_tenant
    database = await get_database()
    agent_id = f"eval-source-{uuid4().hex}"
    async with database.async_session_factory() as session, session.begin():
        session.add(
            Agent(id=agent_id, name=agent_id, is_system_agent=False, llm_config={"model": "openai/gpt-5.4-mini"})
        )
    async with database.async_session_factory() as session:
        change = await prepare_funder_policy_change_in_session(
            session, previous=fence, cap_usd=Decimal("3"), actor="qa", reason="deny large evaluation requests"
        )
        await session.commit()
    await deliver_funder_policy_change(database.async_session_factory, authority, change_id=change)
    monkeypatch.setattr(outbox_service, "schedule_outbox_apply", lambda *_args: None)
    monkeypatch.setattr(usage_recording, "schedule_outbox_apply", lambda *_args: None)
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"eval-isolation-{uuid4().hex}"),
        tenant_name=processing_tenant,
        runtime_budget_context=budget_context,
    )
    monkeypatch.setattr(evals_endpoint, "get_execution_principal", AsyncMock(return_value=principal))
    monkeypatch.setattr(evals_endpoint, "validate_run_agent", AsyncMock())
    monkeypatch.setattr(evals_endpoint, "evaluation_judge_config", AsyncMock(return_value=("judge-agent", _JUDGE)))
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(evals_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[evals_endpoint.get_current_principal] = lambda: principal

    outcomes: dict[str, tuple] = {}
    budget_admission = asyncio.Lock()

    async def admit(conversation_id: str, *, max_tokens: int, expensive: bool = False):
        snapshot = captured_chat_price_snapshot()
        if expensive:
            snapshot = replace(
                snapshot, rates=tuple(replace(rate, unit_price=Decimal("1000")) for rate in snapshot.rates)
            )
        return await dispatch_admission.arm_provider_dispatch_accounting(
            tenant_id=processing_tenant,
            model="openai/gpt-5.4-mini",
            usage_event_key=uuid4().hex,
            price_snapshot=snapshot,
            charge_plan=_local_charge_plan("openai/gpt-5.4-mini"),
            request_params={"messages": [{"role": "user", "content": "hello"}], "max_tokens": max_tokens},
            context=LLMUsageContext(conversation_id=conversation_id, budget_context=budget_context),
        )

    async def budget_denial(conversation_id: str, *, authority_available: bool) -> Exception:
        async with budget_admission:
            if not authority_available:
                monkeypatch.setattr(funder_runtime.funder_runtime, "authority", None)
            try:
                # The expensive route reserves at least $10 against a $3 cap.
                await admit(conversation_id, max_tokens=10_000, expensive=True)
            except (BudgetLimitReached, llm.BudgetEnforcementUnavailable) as exc:
                return exc
            finally:
                monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
        raise AssertionError("budget admission unexpectedly allowed the dispatch")

    async def dispatch_without_outcome(conversation_id: str) -> None:
        async with budget_admission:
            attempt = await admit(conversation_id, max_tokens=100)
        await record_provider_dispatch_unknown(attempt, reason="scripted provider failure")

    async def scripted_chat(*, request, current_user, evaluation: EvalChatContext, **_kwargs):
        experiment_id = evaluation.experiment_id
        assert experiment_id is not None
        kind, value, charge = outcomes[experiment_id]
        conversation_id = f"conv_{uuid4().hex[:12]}"
        if kind in {"failed", "raise_after_dispatch"}:
            await dispatch_without_outcome(conversation_id)
        if kind in {"raise", "raise_after_dispatch"}:
            raise value
        if kind == "budget_limit":
            value = await budget_denial(conversation_id, authority_available=True)
        elif kind == "budget_unavailable":
            value = await budget_denial(conversation_id, authority_available=False)
        root_call_id = f"call_{uuid4().hex[:12]}"
        answered = kind == "answer"
        async with database.async_session_factory() as session, session.begin():
            session.add(
                Conversation(
                    id=conversation_id,
                    owner_user_id=current_user.user_id,
                    title="Evaluation",
                    extra_metadata={},
                    origin_type="experiment",
                    origin_id=experiment_id,
                )
            )
            await session.flush()
            session.add_all(
                [
                    ConversationPart(id=request.message_id, conversation_id=conversation_id, part_type="user", seq=1),
                    ConversationRun(
                        id=f"run_{uuid4().hex}",
                        conversation_id=conversation_id,
                        message_id=request.message_id,
                        root_call_id=root_call_id,
                        user_id=current_user.user_id,
                        status="completed" if answered else "failed",
                        error_info=None if answered else _error_info(value, root_call_id),
                    ),
                    ExecutionMetric(
                        id=f"metric_{uuid4().hex}",
                        call_id=root_call_id,
                        conversation_id=conversation_id,
                        execution_type="agent",
                        total_tokens=100,
                        duration_ms=1_000,
                        success=answered,
                    ),
                ]
            )
            if answered:
                session.add(
                    ConversationPart(
                        id=f"part_{uuid4().hex}",
                        conversation_id=conversation_id,
                        part_type="agent_text",
                        seq=2,
                        content=value,
                        call_id=root_call_id,
                        root_call_id=root_call_id,
                    )
                )
        if answered:
            await _settle(
                await _admitted_attempt(processing_tenant, conversation_id, budget_context), conversation_id, charge
            )
        return {"conversation_id": conversation_id, "message_id": request.message_id, "in_progress": True}

    monkeypatch.setattr(evals_endpoint, "execute_agent_chat", scripted_chat)
    pass_verdict = (
        '{"verdict":"pass","reason":"Matches the expected answer.",'
        '"turns":[{"turn":1,"verdict":"pass","reason":"Matches the expected answer."}]}'
    )
    fail_verdict = (
        '{"verdict":"fail","reason":"Contradicts the expected answer.",'
        '"turns":[{"turn":1,"verdict":"fail","reason":"Contradicts the expected answer."}]}'
    )

    async def run_queued_job(run: dict) -> dict:
        async with database.async_session_factory() as session:
            job = (
                await session.execute(
                    text(
                        "SELECT batch_jobs.id, metadata, created_by_user_id FROM batch_jobs "
                        "JOIN evaluation_runs ON evaluation_runs.active_job_id = batch_jobs.id "
                        "WHERE evaluation_runs.id = :run_id"
                    ),
                    {"run_id": run["id"]},
                )
            ).one()
        # The batch worker binds each job's tenant; the eval job clears its context on exit.
        async with tenant_context(processing_tenant):
            await evals_endpoint.process_evaluation_run_job(
                job_id=job.id,
                request_payload=_request_payload_from_job(dict(job._mapping), job.metadata),
                budget_context=job.metadata["budget_context"],
                tenant_id=processing_tenant,
                user_id=job.created_by_user_id,
            )
        # The eval job clears its tenant on exit; the outbox worker only applies its own tenant's usage.
        async with tenant_context(processing_tenant):
            await _deliver_usage()
        response = await client.get(f"/api/v1/evals/runs/{run['id']}")
        assert response.status_code == 200
        return response.json()

    def slots(run: dict) -> dict[tuple[int, int, int], dict]:
        return {
            (question["position"], attempt["candidate_position"], attempt["attempt_number"]): attempt
            for question in run["questions"]
            for attempt in question["candidate_attempts"]
        }

    def outcome(attempt: dict) -> tuple:
        judges = [(judge["status"], judge["error_category"]) for judge in attempt["judge_attempts"]]
        return attempt["status"], attempt["error_category"], attempt["conversation_id"] is not None, judges

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        question_set = await client.post(
            "/api/v1/evals/question-sets",
            json={
                "name": "Failure isolation",
                "questions": [
                    {"turns": [{"question": "What changed?", "expected_answer": "The release changed."}]},
                    {"turns": [{"question": "What is next?", "expected_answer": "Review the new flow."}]},
                ],
            },
        )
        assert question_set.status_code == 201, question_set.text
        created = await client.post(
            "/api/v1/evals/runs",
            headers={"Idempotency-Key": "failure-isolation"},
            json={
                "question_set_ids": [question_set.json()["id"]],
                "agent_id": agent_id,
                "candidates": [
                    {"model_id": model_id, "reasoning": {"mode": "omitted"}}
                    for model_id in (
                        "openai/gpt-5.4-mini",
                        "anthropic/claude-sonnet-4-6",
                        "openai/gpt-5.4-nano",
                        "xai/grok-4",
                    )
                ],
            },
        )
        assert created.status_code == 202, created.text
        run = created.json()
        planned = slots(run)
        scripts = {
            (0, 0): ("answer", "The release changed.", "0.1037"),
            (0, 1): ("raise", HTTPException(status_code=404, detail="Agent with ID 'agent-a' not found"), None),
            (0, 2): ("budget_limit", None, None),
            (0, 3): ("answer", "The release changed.", "0.3001"),
            (1, 0): ("answer", "Nothing is next.", "0.2016"),
            (1, 1): (
                "failed",
                litellm.ServiceUnavailableError(
                    message="overloaded", llm_provider="anthropic", model="anthropic/claude-sonnet-4-6"
                ),
                None,
            ),
            (1, 2): ("budget_unavailable", None, None),
            (1, 3): ("raise_after_dispatch", ConnectionResetError("connection reset after request handoff"), None),
        }
        judge_scripts = {
            (0, 0): ("answer", pass_verdict, "0.0112"),
            (0, 3): ("answer", "The candidate looks right to me.", "0.0305"),
            (1, 0): ("answer", fail_verdict, "0.0207"),
        }
        for (question, position), script in scripts.items():
            attempt = planned[(question, position, 1)]
            outcomes[attempt["id"]] = script
            if (question, position) in judge_scripts:
                outcomes[attempt["judge_attempts"][0]["id"]] = judge_scripts[(question, position)]

        run = await run_queued_job(run)

        assert run["status"] == "failed"
        first_pass = slots(run)
        assert {slot: outcome(attempt) for slot, attempt in first_pass.items()} == {
            (0, 0, 1): ("completed", None, True, [("completed", None)]),
            (0, 1, 1): ("failed", "not_found", False, [("not_run", None)]),
            (0, 2, 1): ("failed", "tenant_budget", True, [("not_run", None)]),
            (0, 3, 1): ("completed", None, True, [("failed", "invalid_judge_verdict")]),
            (1, 0, 1): ("completed", None, True, [("completed", None)]),
            (1, 1, 1): ("unknown", "provider_unavailable", True, [("not_run", None)]),
            (1, 2, 1): ("failed", "budget_enforcement", True, [("not_run", None)]),
            (1, 3, 1): ("unknown", "internal_error", False, [("not_run", None)]),
        }
        assert "Agent with ID 'agent-a' not found" in first_pass[(0, 1, 1)]["error"]
        assert "The monthly AI budget has been reached" in first_pass[(0, 2, 1)]["error"]
        assert "overloaded" in first_pass[(1, 1, 1)]["error"]
        assert first_pass[(0, 3, 1)]["candidate_answer"] == "The release changed."

        report = (await client.get(f"/api/v1/evals/runs/{run['id']}/report")).json()

        def coverage(metric: dict) -> tuple:
            return (
                metric["status"],
                metric["value"],
                metric["numerator"],
                metric["denominator"],
                metric["covered_attempts"],
                metric["total_attempts"],
            )

        quality = {
            candidate["candidate_position"]: (
                candidate["scored_attempts"],
                candidate["planned_task_success"]["status"],
                coverage(candidate["conditional_accuracy"]),
                candidate["scoring_coverage"]["value"],
            )
            for candidate in report["candidates"]
        }
        assert quality == {
            0: (2, "available", ("available", 0.5, 1.0, 2, 2, 2), 1.0),
            1: (0, "available", ("unavailable", None, None, None, 0, 2), 0.0),
            2: (0, "available", ("unavailable", None, None, None, 0, 2), 0.0),
            3: (0, "available", ("unavailable", None, None, None, 0, 2), 0.0),
        }
        # Catches one unknown attempt hiding a candidate's exact settled spend and metrics: candidate 3 answered
        # question 0 for exactly $0.3001 and lost question 1 after dispatch, so its mean covers the settled
        # attempt only. Candidate 1's settled attempt never executed, so nothing is known about its spend.
        assert {
            candidate["candidate_position"]: tuple(
                coverage(candidate[metric]) for metric in ("cost", "tokens", "latency")
            )
            for candidate in report["candidates"]
        } == {
            0: (
                ("available", 0.15265, 0.3053, 2, 2, 2),
                ("available", 100.0, 200.0, 2, 2, 2),
                ("available", 1.0, 2.0, 2, 2, 2),
            ),
            1: (
                ("incomplete", None, None, 0, 1, 2),
                ("incomplete", None, None, 0, 1, 2),
                ("incomplete", None, None, 0, 1, 2),
            ),
            2: (
                ("available", 0.0, 0.0, 2, 2, 2),
                ("available", 100.0, 200.0, 2, 2, 2),
                ("unavailable", None, None, 0, 2, 2),
            ),
            3: (
                ("partial", 0.3001, 0.3001, 1, 1, 2),
                ("partial", 100.0, 100.0, 1, 1, 2),
                ("partial", 1.0, 1.0, 1, 1, 2),
            ),
        }
        # Question 0 holds the budget refusal (a conversation, no dispatch): a known zero. Question 1 totals the
        # settled answer, its judge, and the refusal; its two unknown attempts stay out of the value.
        assert [
            (coverage(question["total_cost"]), coverage(question["total_execution_time"]))
            for question in report["questions"]
        ] == [
            (("available", 0.4455, 0.4455, 5, 8, 8), ("available", 5.0, 5.0, 5, 8, 8)),
            (("partial", 0.2223, 0.2223, 3, 6, 8), ("partial", 3.0, 3.0, 3, 6, 8)),
        ]
        assert (coverage(report["total_cost"]), coverage(report["total_execution_time"])) == (
            ("partial", 0.6678, 0.6678, 8, 14, 16),
            ("partial", 8.0, 8.0, 8, 14, 16),
        )

        candidate_source = first_pass[(0, 1, 1)]
        for _ in range(2):
            rerun = await client.post(
                f"/api/v1/evals/runs/{run['id']}/candidate-attempts/{candidate_source['id']}/rerun",
                headers={"Idempotency-Key": "rerun-rejected-candidate"},
            )
            assert rerun.status_code == 202, rerun.text
        candidate_rerun = slots(rerun.json())[(0, 1, 2)]
        outcomes[candidate_rerun["id"]] = ("answer", "The release changed.", "0.05")
        outcomes[candidate_rerun["judge_attempts"][0]["id"]] = ("answer", pass_verdict, "0.01")
        run = await run_queued_job(rerun.json())

        judge_source = first_pass[(0, 3, 1)]["judge_attempts"][0]
        rerun = await client.post(
            f"/api/v1/evals/runs/{run['id']}/judge-attempts/{judge_source['id']}/rerun",
            headers={"Idempotency-Key": "rerun-malformed-judge"},
        )
        assert rerun.status_code == 202, rerun.text
        judge_rerun = next(
            judge for judge in slots(rerun.json())[(0, 3, 1)]["judge_attempts"] if judge["attempt_number"] == 2
        )
        outcomes[judge_rerun["id"]] = ("answer", fail_verdict, "0.03")
        run = await run_queued_job(rerun.json())

        question_rerun = await client.post(
            f"/api/v1/evals/runs/{run['id']}/questions/{run['questions'][1]['id']}/rerun",
            headers={"Idempotency-Key": "rerun-second-question"},
        )
        assert question_rerun.status_code == 202, question_rerun.text
        question_scripts = {
            0: (
                "failed",
                litellm.ServiceUnavailableError(
                    message="overloaded", llm_provider="openai", model="openai/gpt-5.4-mini"
                ),
                None,
            ),
            1: ("answer", "Review the new flow.", "0.20"),
            2: ("answer", "Review the new flow.", "0.20"),
            3: ("answer", "Review the new flow.", "0.20"),
        }
        question_judges = {1: pass_verdict, 2: "not a verdict", 3: pass_verdict}
        for position, script in question_scripts.items():
            attempt = slots(question_rerun.json())[(1, position, 2)]
            outcomes[attempt["id"]] = script
            if position in question_judges:
                outcomes[attempt["judge_attempts"][0]["id"]] = ("answer", question_judges[position], "0.01")
        run = await run_queued_job(question_rerun.json())

        final = slots(run)
        assert sorted(final) == sorted([*first_pass, (0, 1, 2), (1, 0, 2), (1, 1, 2), (1, 2, 2), (1, 3, 2)])
        for slot, original in first_pass.items():
            preserved = final[slot]
            assert (preserved["status"], preserved["error"], preserved["error_category"]) == (
                original["status"],
                original["error"],
                original["error_category"],
            )
            assert preserved["conversation_id"] == original["conversation_id"]
            assert preserved["judge_attempts"][0] == original["judge_attempts"][0]
        assert [
            (judge["attempt_number"], judge["status"], judge["verdict"]["verdict"] if judge["verdict"] else None)
            for judge in final[(0, 3, 1)]["judge_attempts"]
        ] == [(1, "failed", None), (2, "completed", "fail")]
        assert outcome(final[(1, 0, 2)]) == ("unknown", "provider_unavailable", True, [("not_run", None)])
        assert outcome(final[(1, 2, 2)]) == ("completed", None, True, [("failed", "invalid_judge_verdict")])

        report = (await client.get(f"/api/v1/evals/runs/{run['id']}/report")).json()
        assert {
            candidate["candidate_position"]: (
                candidate["scored_attempts"],
                candidate["conditional_accuracy"]["value"],
                candidate["scoring_coverage"]["value"],
            )
            for candidate in report["candidates"]
        } == {0: (1, 1.0, 0.5), 1: (2, 1.0, 1.0), 2: (0, None, 0.0), 3: (2, 0.5, 1.0)}


async def test_run_preflight_reports_planned_slots_and_live_admission_headroom(
    funded_processing_tenant, monkeypatch
) -> None:
    """Fails when the run form's pre-dispatch view disagrees with the limits admission enforces.

    The shared cap and remaining headroom must be the enrolled Redis authority's
    values (including another call's in-flight hold), and preflight must queue nothing.
    """
    context, fence, authority = funded_processing_tenant
    judge_agent = SimpleNamespace(
        _db_agent_id="judge-agent", config=SimpleNamespace(llm_config={"model": _JUDGE.model_id})
    )
    monkeypatch.setattr(
        evals_endpoint,
        "get_agent_registry",
        lambda: SimpleNamespace(
            get_agent_by_name=AsyncMock(return_value=judge_agent),
            get_agents_by_id=AsyncMock(
                return_value=SimpleNamespace(errors_by_id={}, agents_by_id={"agent-a": object()})
            ),
        ),
    )
    owner_user_id = canonical_test_user_id(f"eval-preflight-{uuid4().hex}")
    principal = authenticated_principal_fixture(
        user_id=owner_user_id, tenant_name=get_current_tenant(), runtime_budget_context=context
    )
    question_set_id = await EvaluationRunService.create_question_set(
        owner_user_id=owner_user_id,
        question_set=EvaluationQuestionSetInput(
            name="Preflight",
            questions=[
                EvaluationQuestionInput(turns=[QuestionTurn(question="One?", expected_answer="1")]),
                EvaluationQuestionInput(turns=[QuestionTurn(question="Two?", expected_answer="2")]),
            ],
        ),
    )
    packaged = packaged_question_set_page(offset=0, limit=1)[0]
    # In-flight holds from other provider calls on the shared funder and on this user.
    assert await authority.reserve(fence, uuid4(), "c" * 64, Decimal("12.5")) == "applied"
    user_counter = UserCounter(fence.shard, fence.period_start, owner_user_id)
    assert (
        await UserRedisCounter(authority.redis).reserve(
            user_counter, uuid4(), "d" * 64, Decimal("2.25"), Decimal("100")
        )
        == "applied"
    )

    app = FastAPI()

    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(evals_endpoint.router)
    app.dependency_overrides[evals_endpoint.get_current_principal] = lambda: principal
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/evals/runs/preflight",
            json={
                "question_set_ids": [question_set_id, packaged.id],
                "agent_id": "agent-a",
                "candidates": [
                    {"model_id": "openai/gpt-5.4-mini", "reasoning": {"mode": "omitted"}},
                    {"model_id": "anthropic/claude-sonnet-4-6", "reasoning": {"mode": "omitted"}},
                ],
                "max_cost_usd": "7.5",
            },
        )

    assert response.status_code == 200, response.text
    body = response.json()
    planned_slots = (2 + len(packaged.questions)) * 2
    assert (body["candidate_slots"], body["judge_slots"]) == (planned_slots, planned_slots)
    assert Decimal(body["max_cost_usd"]) == Decimal("7.5")
    assert (body["budget_status"], body["budget_unavailable_reason"]) == ("available", None)
    # Holds on calls without an exact charge are reported apart from settled spend.
    assert {key: Decimal(value) for key, value in body["shared_budget"].items()} == {
        "cap_usd": fence.cap_usd,
        "settled_usd": Decimal(0),
        "held_usd": Decimal("12.5"),
        "remaining_usd": fence.cap_usd - Decimal("12.5"),
    }
    # The provisioned default policy enforces a $100 monthly per-user cap.
    assert {key: Decimal(value) for key, value in body["user_budget"].items()} == {
        "cap_usd": Decimal("100"),
        "settled_usd": Decimal(0),
        "held_usd": Decimal("2.25"),
        "remaining_usd": Decimal("97.75"),
    }
    database = await get_database()
    async with database.async_session_factory() as session:
        owner = {"owner": owner_user_id}
        assert (
            await session.scalar(text("SELECT count(*) FROM evaluation_runs WHERE owner_user_id = :owner"), owner) == 0
        )
        assert (
            await session.scalar(text("SELECT count(*) FROM batch_jobs WHERE created_by_user_id = :owner"), owner) == 0
        )


@pytest.mark.usefixtures("seeded_worker_registry")
async def test_evaluation_survives_database_admission_timeout_without_replaying_model_calls(
    processing_tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pending attempts survive admission timeouts and a completed answer is saved without another model call."""
    database = await get_database()
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"eval-admission-{uuid4().hex}"), tenant_name=processing_tenant
    )
    monkeypatch.setattr(evals_endpoint, "EVALUATION_CANDIDATE_CONCURRENCY_LIMIT", 1)
    monkeypatch.setattr(evals_endpoint, "set_request_tool_context", AsyncMock())
    monkeypatch.setattr(evals_endpoint, "get_conversation_trace", AsyncMock(return_value={"calls": []}))

    calls: Counter[str] = Counter()

    async def fake_provider(*, request, current_user, evaluation: EvalChatContext, **_kwargs):
        attempt_id = evaluation.experiment_id
        assert attempt_id is not None
        calls[attempt_id] += 1
        conversation_id = f"conv_{uuid4().hex}"
        async with database.async_session_factory() as session, session.begin():
            session.add(
                Conversation(
                    id=conversation_id,
                    owner_user_id=current_user.user_id,
                    title="Evaluation",
                    extra_metadata={},
                    origin_type="experiment",
                    origin_id=attempt_id,
                )
            )
        answer = (
            '{"verdict":"pass","reason":"Matches.","turns":[{"turn":1,"verdict":"pass","reason":"Matches."}]}'
            if request.response_format is not None
            else "42"
        )
        return {"conversation_id": conversation_id, "assistant_message": answer, "run_status": "completed"}

    monkeypatch.setattr(evals_endpoint, "execute_agent_chat", fake_provider)
    question_set_id = await EvaluationRunService.create_question_set(
        owner_user_id=principal.user_id,
        question_set=EvaluationQuestionSetInput(
            name="Database admission",
            questions=[
                EvaluationQuestionInput(turns=[QuestionTurn(question=question, expected_answer="42")])
                for question in ("Six times seven?", "Forty-one plus one?")
            ],
        ),
    )
    run_id = await EvaluationRunService.create_run(
        question_set_ids=[question_set_id],
        agent_id="agent-a",
        candidates=[EvaluationModelConfig(model_id="openai/gpt-5.4-mini", reasoning=ReasoningConfig())],
        judge_agent_id="judge-agent",
        judge=_JUDGE,
        execution_principal=principal,
        idempotency_key=uuid4().hex,
    )
    run = await EvaluationRunService.get_run(run_id=run_id)
    assert run is not None and run.active_job_id
    job_id = run.active_job_id
    job = await get_status(job_id)
    assert job is not None
    metadata = parse_metadata_dict(job["metadata"])
    assert metadata is not None

    gate = _tenant_database_registry._process_gate
    acquire = gate.acquire
    refused: list[str] = []
    saturate_next: str | None = None

    async def acquire_during_contention(timeout: float) -> float:
        nonlocal saturate_next
        phase, saturate_next = saturate_next, None
        if phase is None:
            return await acquire(timeout)
        acquired = 0
        try:
            for _ in range(_tenant_database_registry.settings.process_admission_limit):
                await acquire(timeout)
                acquired += 1
            return await acquire(0.001)
        except DatabaseBusyError:
            refused.append(phase)
            raise
        finally:
            for _ in range(acquired):
                gate.release()

    def saturate_once(phase, operation):
        async def wrapped(**kwargs):
            nonlocal saturate_next
            if phase not in refused:
                saturate_next = phase
            return await operation(**kwargs)

        return wrapped

    monkeypatch.setattr(gate, "acquire", acquire_during_contention)
    for operation_name in ("get_work_item_contexts", "record_candidate_attempt"):
        operation = getattr(EvaluationRunService, operation_name)
        monkeypatch.setattr(EvaluationRunService, operation_name, saturate_once(operation_name, operation))
    monkeypatch.setattr(run_job.evaluation_run_processor_slot, "value", None)
    run_job.register_evaluation_run_job_processor(evals_endpoint.process_evaluation_run_job)
    async with tenant_context(processing_tenant), asyncio.timeout(30):
        await run_job.evaluation_run_job_processor()(
            job_id=job_id,
            request_payload=_request_payload_from_job(job, metadata),
            budget_context=metadata["budget_context"],
            tenant_id=processing_tenant,
            user_id=principal.user_id,
        )

    run = await EvaluationRunService.get_run(run_id=run_id)
    assert run is not None and run.status == "completed"
    assert refused == ["get_work_item_contexts", "record_candidate_attempt"]
    attempts = [item for question in run.questions for item in question.candidate_attempts]
    assert [(attempt.status, attempt.candidate_answer) for attempt in attempts] == [("completed", "42")] * 2
    judges = [judge for attempt in attempts for judge in attempt.judge_attempts]
    assert [(judge.status, judge.verdict["verdict"]) for judge in judges] == [("completed", "pass")] * 2
    assert calls == {attempt.id: 1 for attempt in [*attempts, *judges]}


# Both jobs share the session database through real service paths; bind its tenant as the batch worker would.
@pytest.mark.usefixtures("requires_database", "seeded_worker_registry")
async def test_concurrent_runs_for_two_tenants_progress_together_within_the_fan_out_bound(monkeypatch) -> None:
    """Fails when one process lets an eval job exceed its fan-out bound or serializes another tenant behind it.

    Two tenants' jobs run in one process through real claims, windows and result
    publication. The fake provider records its high-water mark: each job must
    reach exactly its configured bound, both jobs must be in flight at once, and
    every durable item, attempt and job must finish.
    """
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()

    async def get_test_database() -> PostgreSQLSessionPool:
        return database

    monkeypatch.setattr(evaluation_run_service, "get_database", get_test_database)
    monkeypatch.setattr(run_reports, "get_database", get_test_database)
    monkeypatch.setattr(job_store, "get_database", get_test_database)
    monkeypatch.setattr(job_items, "get_database", get_test_database)
    monkeypatch.setattr(evals_endpoint, "EVALUATION_CANDIDATE_CONCURRENCY_LIMIT", 2)
    monkeypatch.setattr(evals_endpoint, "EVALUATION_JUDGE_CONCURRENCY_LIMIT", 1)
    monkeypatch.setattr(evals_endpoint, "set_request_tool_context", AsyncMock())
    monkeypatch.setattr(evals_endpoint, "get_conversation_trace", AsyncMock(return_value={"calls": []}))

    suffix = uuid4().hex
    principals = [
        authenticated_principal_fixture(
            user_id=canonical_test_user_id(f"eval-fleet-{name}-{suffix}"), tenant_name=f"eval-fleet-{name}-{suffix}"
        )
        for name in ("a", "b")
    ]
    active_by_tenant = {(principal.tenant_name, role): 0 for principal in principals for role in ("candidate", "judge")}
    peak_by_tenant = dict(active_by_tenant)
    peak_total = 0
    both_jobs_at_bound = asyncio.Event()
    conversation_ids: list[str] = []
    question_set_ids: list[str] = []
    run_ids: list[str] = []
    job_ids: list[str] = []

    async def fake_provider(*, request, current_user, evaluation: EvalChatContext, **_kwargs):
        experiment_id = evaluation.experiment_id
        assert experiment_id is not None
        nonlocal peak_total
        role = "judge" if request.response_format is not None else "candidate"
        slot = current_user.tenant_name, role
        active_by_tenant[slot] += 1
        peak_by_tenant[slot] = max(peak_by_tenant[slot], active_by_tenant[slot])
        peak_total = max(peak_total, sum(active_by_tenant.values()))
        try:
            if sum(count for (_tenant, kind), count in active_by_tenant.items() if kind == "candidate") == 4:
                both_jobs_at_bound.set()
            await asyncio.wait_for(both_jobs_at_bound.wait(), timeout=10)
            conversation_id = f"conv_{uuid4().hex[:12]}"
            conversation_ids.append(conversation_id)
            async with database.async_session_factory() as session, session.begin():
                session.add(
                    Conversation(
                        id=conversation_id,
                        owner_user_id=current_user.user_id,
                        title="Evaluation",
                        extra_metadata={},
                        origin_type="experiment",
                        origin_id=experiment_id,
                    )
                )
            answer = (
                '{"verdict":"pass","reason":"Matches.","turns":[{"turn":1,"verdict":"pass","reason":"Matches."}]}'
                if request.response_format is not None
                else "42"
            )
            return {"conversation_id": conversation_id, "assistant_message": answer, "run_status": "completed"}
        finally:
            active_by_tenant[slot] -= 1

    monkeypatch.setattr(evals_endpoint, "execute_agent_chat", fake_provider)

    try:
        for principal in principals:
            question_set_id = await EvaluationRunService.create_question_set(
                owner_user_id=principal.user_id,
                question_set=EvaluationQuestionSetInput(
                    name="Fleet bound",
                    questions=[
                        EvaluationQuestionInput(turns=[QuestionTurn(question=f"Q{index}?", expected_answer="42")])
                        for index in range(3)
                    ],
                ),
            )
            question_set_ids.append(question_set_id)
            run_id = await EvaluationRunService.create_run(
                question_set_ids=[question_set_id],
                agent_id="agent-a",
                candidates=[
                    EvaluationModelConfig(model_id="openai/gpt-5.4-mini", reasoning=ReasoningConfig()),
                    EvaluationModelConfig(model_id="anthropic/claude-sonnet-4-6", reasoning=ReasoningConfig()),
                ],
                judge_agent_id="judge-agent",
                judge=_JUDGE,
                execution_principal=principal,
                idempotency_key=f"fleet-bound-{suffix}",
            )
            run_ids.append(run_id)
            run = await EvaluationRunService.get_run(run_id=run_id)
            assert run is not None and run.active_job_id
            job_ids.append(run.active_job_id)

        await asyncio.wait_for(
            asyncio.gather(
                *(
                    evals_endpoint.process_evaluation_run_job(
                        job_id=job_id,
                        request_payload={
                            "run_id": run_id,
                            "principal": EvaluationRunService._principal_snapshot(principal),
                            "model_policy_overlay": None,
                        },
                        budget_context=principal.runtime_budget_context.model_dump(mode="json", by_alias=True),
                        tenant_id=principal.tenant_name,
                        user_id=principal.user_id,
                    )
                    for job_id, run_id, principal in zip(job_ids, run_ids, principals, strict=True)
                )
            ),
            timeout=60,
        )

        assert peak_by_tenant == {
            (principal.tenant_name, role): limit
            for principal in principals
            for role, limit in (("candidate", 2), ("judge", 1))
        }
        assert both_jobs_at_bound.is_set()
        assert peak_total <= 6
        # 3 questions x 2 models: six candidate and six judge chats per tenant.
        assert len(conversation_ids) == 24
        async with database.async_session_factory() as session:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT run.status AS run_status, job.status AS job_status, job.processed_items,
                               count(DISTINCT item.item_index) FILTER (WHERE item.status = 'completed') AS items,
                               count(DISTINCT candidate.id) FILTER (WHERE candidate.status = 'completed') AS candidates,
                               count(DISTINCT judge.id) FILTER (WHERE judge.status = 'completed') AS judges
                        FROM evaluation_runs AS run
                        JOIN batch_jobs AS job ON job.metadata->'config'->>'run_id' = run.id
                        JOIN batch_job_items AS item ON item.job_id = job.id
                        JOIN evaluation_questions AS question ON question.run_id = run.id
                        JOIN evaluation_candidate_attempts AS candidate ON candidate.question_id = question.id
                        JOIN evaluation_judge_attempts AS judge ON judge.candidate_attempt_id = candidate.id
                        WHERE run.id = ANY(:run_ids)
                        GROUP BY run.id, run.status, job.status, job.processed_items
                        """
                    ),
                    {"run_ids": run_ids},
                )
            ).all()
        assert [tuple(row) for row in rows] == [("completed", "completed", 6, 6, 6, 6)] * 2
    finally:
        async with database.async_session_factory() as session, session.begin():
            if job_ids:
                await session.execute(text("DELETE FROM batch_jobs WHERE id = ANY(:ids)"), {"ids": job_ids})
            if run_ids:
                await session.execute(text("DELETE FROM evaluation_runs WHERE id = ANY(:ids)"), {"ids": run_ids})
            if conversation_ids:
                await session.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
            if question_set_ids:
                await session.execute(
                    text("DELETE FROM evaluation_question_sets WHERE id = ANY(:ids)"), {"ids": question_set_ids}
                )
        await database.close()


# Both jobs share the session database through real service paths; bind its tenant as the batch worker would.
@pytest.mark.usefixtures("requires_database", "seeded_worker_registry")
async def test_slow_attempt_does_not_idle_the_other_slots_and_each_item_saves_as_it_finishes(monkeypatch) -> None:
    """Fails when one slow attempt holds back the rest of its job, or a finished item's result waits for others.

    Two slots, four questions. The first question's candidate hangs; the second and third must still run
    through their candidate and judge turns and save their items, and the fourth must take the freed slot.
    The worker is then killed with the first and fourth in flight: exactly the two finished items stay saved.
    Each judge must see its candidate completed when it is dispatched.
    """
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()

    async def get_test_database() -> PostgreSQLSessionPool:
        return database

    monkeypatch.setattr(evaluation_run_service, "get_database", get_test_database)
    monkeypatch.setattr(run_reports, "get_database", get_test_database)
    monkeypatch.setattr(job_store, "get_database", get_test_database)
    monkeypatch.setattr(job_items, "get_database", get_test_database)
    monkeypatch.setattr(evals_endpoint, "EVALUATION_CANDIDATE_CONCURRENCY_LIMIT", 2)
    monkeypatch.setattr(evals_endpoint, "set_request_tool_context", AsyncMock())
    monkeypatch.setattr(evals_endpoint, "get_conversation_trace", AsyncMock(return_value={"calls": []}))

    suffix = uuid4().hex
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"eval-window-{suffix}"), tenant_name=f"eval-window-{suffix}"
    )
    hanging: set[str] = set()
    both_hanging = asyncio.Event()
    finished_items = asyncio.Event()
    saved_indices = set()
    original_save = evals_endpoint.save_results

    async def save_finished(ownership, results):
        result = await original_save(ownership, results)
        saved_indices.update(item["index"] for item in results)
        if {1, 2} <= saved_indices:
            finished_items.set()
        return result

    monkeypatch.setattr(evals_endpoint, "save_results", save_finished)
    judged: dict[str, str] = {}
    conversation_ids: list[str] = []

    async def fake_provider(*, request, current_user, evaluation: EvalChatContext, **_kwargs):
        experiment_id = evaluation.experiment_id
        assert experiment_id is not None
        async with database.async_session_factory() as session:
            if request.response_format is not None:
                candidate = (
                    await session.execute(
                        text(
                            """
                            SELECT candidate.status, question.turns -> 0 ->> 'question' AS question
                            FROM evaluation_judge_attempts AS judge
                            JOIN evaluation_candidate_attempts AS candidate ON candidate.id = judge.candidate_attempt_id
                            JOIN evaluation_questions AS question ON question.id = candidate.question_id
                            WHERE judge.id = :id
                            """
                        ),
                        {"id": experiment_id},
                    )
                ).one()
                judged[candidate.question] = candidate.status
        if request.message in {"Q0?", "Q3?"}:
            hanging.add(request.message)
            if len(hanging) == 2:
                both_hanging.set()
            await asyncio.Event().wait()
        conversation_id = f"conv_{uuid4().hex[:12]}"
        conversation_ids.append(conversation_id)
        async with database.async_session_factory() as session, session.begin():
            session.add(
                Conversation(
                    id=conversation_id,
                    owner_user_id=current_user.user_id,
                    title="Evaluation",
                    extra_metadata={},
                    origin_type="experiment",
                    origin_id=experiment_id,
                )
            )
        answer = (
            '{"verdict":"pass","reason":"Matches.","turns":[{"turn":1,"verdict":"pass","reason":"Matches."}]}'
            if request.response_format is not None
            else "42"
        )
        return {"conversation_id": conversation_id, "assistant_message": answer, "run_status": "completed"}

    monkeypatch.setattr(evals_endpoint, "execute_agent_chat", fake_provider)

    question_set_id = await EvaluationRunService.create_question_set(
        owner_user_id=principal.user_id,
        question_set=EvaluationQuestionSetInput(
            name="Sliding window",
            questions=[
                EvaluationQuestionInput(turns=[QuestionTurn(question=f"Q{index}?", expected_answer="42")])
                for index in range(4)
            ],
        ),
    )
    run_id = await EvaluationRunService.create_run(
        question_set_ids=[question_set_id],
        agent_id="agent-a",
        candidates=[EvaluationModelConfig(model_id="openai/gpt-5.4-mini", reasoning=ReasoningConfig())],
        judge_agent_id="judge-agent",
        judge=_JUDGE,
        execution_principal=principal,
        idempotency_key=f"sliding-window-{suffix}",
    )
    run = await EvaluationRunService.get_run(run_id=run_id)
    assert run is not None and run.active_job_id
    job_id = run.active_job_id
    try:
        worker = asyncio.create_task(
            evals_endpoint.process_evaluation_run_job(
                job_id=job_id,
                request_payload={
                    "run_id": run_id,
                    "principal": EvaluationRunService._principal_snapshot(principal),
                    "model_policy_overlay": None,
                },
                budget_context=principal.runtime_budget_context.model_dump(mode="json", by_alias=True),
                tenant_id=principal.tenant_name,
                user_id=principal.user_id,
            )
        )
        await asyncio.wait_for(both_hanging.wait(), timeout=10)
        await asyncio.wait_for(finished_items.wait(), timeout=10)
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker

        async with database.async_session_factory() as session:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT item.status AS item_status, candidate.status AS candidate_status,
                               judge.status AS judge_status
                        FROM batch_job_items AS item
                        JOIN evaluation_candidate_attempts AS candidate
                          ON candidate.id = item.item_data->>'candidate_attempt_id'
                        JOIN evaluation_judge_attempts AS judge ON judge.candidate_attempt_id = candidate.id
                        WHERE item.job_id = :job_id
                        ORDER BY item.item_index
                        """
                    ),
                    {"job_id": job_id},
                )
            ).all()
        assert [tuple(row) for row in rows] == [
            ("pending", "running", "pending"),
            ("completed", "completed", "completed"),
            ("completed", "completed", "completed"),
            ("pending", "running", "pending"),
        ]
        assert judged == {"Q1?": "completed", "Q2?": "completed"}
    finally:
        async with database.async_session_factory() as session, session.begin():
            await session.execute(text("DELETE FROM batch_jobs WHERE id = :id"), {"id": job_id})
            await session.execute(text("DELETE FROM evaluation_runs WHERE id = :id"), {"id": run_id})
            await session.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
            await session.execute(text("DELETE FROM evaluation_question_sets WHERE id = :id"), {"id": question_set_id})
        await database.close()


@pytest.mark.usefixtures("seeded_worker_registry")
async def test_capped_run_counts_every_candidate_judge_recovery_and_rerun_call_on_one_counter(
    funded_processing_tenant, monkeypatch
) -> None:
    """A worker interruption keeps its reservation until late settlement. The recovered candidate, judge
    and rejudge share the same cap. A further candidate cannot fit even though a small balance remains.
    """

    context, fence, authority = funded_processing_tenant
    tenant = get_current_tenant()
    monkeypatch.setattr(evals_endpoint, "EVALUATION_CANDIDATE_CONCURRENCY_LIMIT", 1)
    monkeypatch.setattr(evals_endpoint, "set_request_tool_context", AsyncMock())
    monkeypatch.setattr(evals_endpoint, "get_conversation_trace", AsyncMock(return_value={"calls": []}))
    monkeypatch.setattr(evals_endpoint, "validate_run_agent", AsyncMock())
    monkeypatch.setattr(evals_endpoint, "evaluation_judge_config", AsyncMock(return_value=("judge-agent", _JUDGE)))
    monkeypatch.setattr(litellm_transport.litellm, "token_counter", lambda **_: 1000)
    owner_user_id = canonical_test_user_id(f"eval-run-cap-{uuid4().hex}")
    principal = authenticated_principal_fixture(
        user_id=owner_user_id, tenant_name=tenant, runtime_budget_context=context
    )
    database = await get_database()
    agent_id = f"eval-source-{uuid4().hex}"
    async with database.async_session_factory() as session, session.begin():
        session.add(
            Agent(id=agent_id, name=agent_id, is_system_agent=False, llm_config={"model": "openai/gpt-5.4-mini"})
        )
    dispatched: dict[str, object] = {}
    interrupted = asyncio.Event()
    hang_experiment: str | None = None

    async def provider_turn(*, request, current_user, evaluation: EvalChatContext, **_kwargs):
        experiment_id = evaluation.experiment_id
        assert experiment_id is not None
        # A denial raises before any conversation exists: the eval must still know nothing was charged.
        token = current_auth_principal.set(current_user)
        try:
            dispatched[experiment_id] = await dispatch_admission.arm_provider_dispatch_accounting(
                tenant_id=current_user.tenant_name,
                model="openai/gpt-5.4-mini",
                usage_event_key=uuid4().hex,
                price_snapshot=captured_chat_price_snapshot(),
                # Settled by `record`, which reports the local-development billing scope.
                charge_plan=replace(
                    _local_charge_plan("openai/gpt-5.4-mini"),
                    billing_scope_id="local-development",
                    credential_version_id="local-development",
                ),
                request_params={"messages": [{"role": "user", "content": request.message}], "max_tokens": 125000},
                context=LLMUsageContext(budget_context=current_user.runtime_budget_context),
            )
        finally:
            current_auth_principal.reset(token)
        conversation_id = f"conv_{uuid4().hex[:12]}"
        async with database.async_session_factory() as session, session.begin():
            session.add(
                Conversation(
                    id=conversation_id,
                    owner_user_id=current_user.user_id,
                    title="Evaluation",
                    extra_metadata={},
                    origin_type="experiment",
                    origin_id=experiment_id,
                )
            )
        async with database.async_session_factory() as session, session.begin():
            session.add(
                ConversationPart(
                    id=request.message_id,
                    conversation_id=conversation_id,
                    part_type="user",
                    seq=1,
                    content=request.message,
                )
            )
        if experiment_id == hang_experiment:
            interrupted.set()
            await asyncio.Event().wait()
        await record(dispatched[experiment_id])
        answer = (
            '{"verdict":"pass","reason":"Matches.","turns":[{"turn":1,"verdict":"pass","reason":"Matches."}]}'
            if request.response_format is not None
            else "42"
        )
        return {"conversation_id": conversation_id, "assistant_message": answer, "run_status": "completed"}

    monkeypatch.setattr(evals_endpoint, "execute_agent_chat", provider_turn)

    async def run_job(run_id: str) -> None:
        # The batch worker binds each job's tenant; the eval job clears its context on exit.
        async with tenant_context(tenant):
            await process_job(run_id)

    async def process_job(run_id: str) -> None:
        run = await EvaluationRunService.get_run(run_id=run_id)
        assert run is not None and run.active_job_id
        await evals_endpoint.process_evaluation_run_job(
            job_id=run.active_job_id,
            request_payload={
                "run_id": run_id,
                "principal": EvaluationRunService._principal_snapshot(principal),
                "model_policy_overlay": None,
            },
            budget_context=context.model_dump(mode="json", by_alias=True),
            tenant_id=tenant,
            user_id=owner_user_id,
        )

    runs = RunRedisCounter(authority.redis)
    question_set_id = await EvaluationRunService.create_question_set(
        owner_user_id=owner_user_id,
        question_set=EvaluationQuestionSetInput(
            name="Run cap",
            questions=[
                EvaluationQuestionInput(turns=[QuestionTurn(question="What is the answer?", expected_answer="42")])
            ],
        ),
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(evals_endpoint.router)
    app.dependency_overrides[evals_endpoint.get_current_principal] = lambda: principal
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(
            "/evals/runs",
            headers={"Idempotency-Key": f"run-cap-{uuid4().hex}"},
            json={
                "question_set_ids": [question_set_id],
                "agent_id": agent_id,
                "candidates": [
                    {"model_id": "openai/gpt-5.4-mini", "reasoning": {"mode": "omitted"}},
                    {"model_id": "anthropic/claude-sonnet-4-6", "reasoning": {"mode": "omitted"}},
                ],
                "max_cost_usd": "1.00025",
            },
        )
        assert created.status_code == 202, created.text
        run_id = created.json()["id"]
        assert Decimal(created.json()["max_cost_usd"]) == Decimal("1.00025")
        run_counter = RunCounter(fence.shard, run_id)
        first, second = created.json()["questions"][0]["candidate_attempts"]

        # Worker 1 is killed while the first candidate's admitted call is in flight.
        hang_experiment = first["id"]
        worker = asyncio.create_task(run_job(run_id))
        await asyncio.wait_for(interrupted.wait(), timeout=30)
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
        hang_experiment = None
        assert (await runs.read(run_counter))[1:] == (0, Decimal("0.25025"))

        job_id = (await EvaluationRunService.get_run(run_id=run_id)).active_job_id
        async with database.async_session_factory() as session, session.begin():
            await session.execute(
                text("UPDATE batch_jobs SET lease_expires_at = now() - interval '1 second' WHERE id = :id"),
                {"id": job_id},
            )
        async with tenant_context(tenant):
            assert await recover_stale_async_jobs(tenant_id=tenant) == 1
        await run_job(run_id)

        run = (await client.get(f"/evals/runs/{run_id}")).json()
        interrupted_attempt, completed_attempt = run["questions"][0]["candidate_attempts"]
        assert (interrupted_attempt["status"], interrupted_attempt["error_category"]) == ("unknown", "unknown_outcome")
        assert interrupted_attempt["judge_attempts"][0]["status"] == "not_run"
        assert completed_attempt["status"] == "completed"
        judge = completed_attempt["judge_attempts"][0]
        assert (judge["status"], judge["error_category"]) == ("completed", None)
        assert (run["status"], Decimal(run["max_cost_usd"])) == ("failed", Decimal("1.00025"))
        assert (await runs.read(run_counter))[1:] == (Decimal("0.50"), Decimal("0.25025"))

        # The interrupted call's exact receipt arrives late and is counted once.
        async with tenant_context(tenant):
            await record(dispatched[first["id"]])
            # Settlement applied the late charge itself, so the lane has nothing to deliver.
            assert await deliver_funder_events(database.async_session_factory, authority, tenant_id=tenant) == 0
        assert (await runs.read(run_counter))[1:] == (Decimal("0.75"), 0)

        rerun = await client.post(
            f"/evals/runs/{run_id}/judge-attempts/{judge['id']}/rerun",
            headers={"Idempotency-Key": f"run-cap-rerun-{uuid4().hex}"},
        )
        assert rerun.status_code == 202, rerun.text
        # A judge rerun reads the candidate's persisted answer rather than calling the candidate again.
        monkeypatch.setattr(
            evals_endpoint,
            "existing_chat_response_payload",
            AsyncMock(return_value={"assistant_message": "42", "run_status": "completed"}),
        )
        await run_job(run_id)
        run = (await client.get(f"/evals/runs/{run_id}")).json()
        rerun_judge = run["questions"][0]["candidate_attempts"][1]["judge_attempts"][-1]
        assert (rerun_judge["attempt_number"], rerun_judge["status"], rerun_judge["error_category"]) == (
            2,
            "completed",
            None,
        )

        rerun = await client.post(
            f"/evals/runs/{run_id}/candidate-attempts/{first['id']}/rerun",
            headers={"Idempotency-Key": f"run-cap-rerun-{uuid4().hex}"},
        )
        assert rerun.status_code == 202, rerun.text
        await run_job(run_id)
        run = (await client.get(f"/evals/runs/{run_id}")).json()
        refused = next(
            attempt
            for attempt in run["questions"][0]["candidate_attempts"]
            if attempt["candidate_position"] == 0 and attempt["attempt_number"] == 2
        )
        assert (refused["status"], refused["error_category"]) == ("failed", "run_budget")

        report = (await client.get(f"/evals/runs/{run_id}/report")).json()
        listed = (await client.get("/evals/runs")).json()["runs"]
    assert report["run_budget"] == {
        "status": "available",
        "unavailable_reason": None,
        "limit": {
            "cap_usd": "1.00025000",
            "settled_usd": "1",
            "held_usd": "0",
            "remaining_usd": "0.00025000",
        },
    }
    # The list is tenant-wide, so other tests' runs in this tenant are listed too.
    assert [Decimal(item["max_cost_usd"]) for item in listed if item["id"] == run_id] == [Decimal("1.00025")]
    async with database.async_session_factory() as session:
        phases = dict(
            (
                await session.execute(
                    text(
                        "SELECT phase, count(*) FROM provider_attempt_evidence"
                        " WHERE evidence #>> '{dispatch_evidence,funding,run_budget,run_id}' = :run_id GROUP BY phase"
                    ),
                    {"run_id": run_id},
                )
            ).all()
        )
    # Two candidate calls, one settled late, two judge calls and one run-cap denial; nothing else dispatched.
    assert phases == {"settled": 4, "rejected": 1}


@pytest.mark.parametrize(
    ("concurrent", "call_cost", "cap", "completed", "rebuild"),
    [
        (6, Decimal("0.01"), "2.00", 6, False),
        (2, Decimal("0.01"), "0.55", 6, False),
        (2, Decimal("0.12"), "0.50050", 2, False),
        (1, Decimal("0.01"), "0.45", 6, True),
    ],
    ids=["spend_below_cap", "reuse_released_holds", "insufficient_for_judging", "rebuild_during_queue"],
)
async def test_capped_run_checks_candidate_and_judge_reservations(
    funded_processing_tenant, monkeypatch, concurrent, call_cost, cap, completed, rebuild
) -> None:
    """Every concurrent call reserves $0.25025. The tight run fits two candidates but cannot fund judging.
    Complete runs supply follow-up estimates, and automatic launches count against their conversation.
    """

    context, fence, authority = funded_processing_tenant
    tenant = get_current_tenant()
    monkeypatch.setattr(evals_endpoint, "set_request_tool_context", AsyncMock())
    monkeypatch.setattr(evals_endpoint, "get_conversation_trace", AsyncMock(return_value={"calls": []}))
    monkeypatch.setattr(evals_endpoint, "validate_run_agent", AsyncMock())
    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", DatabaseBackedRegistry(cache_enabled=False))
    await shared_registry.get_agent_registry().ensure_tenant_ready()
    monkeypatch.setattr(evals_endpoint, "evaluation_judge_config", AsyncMock(return_value=("judge-agent", _JUDGE)))
    monkeypatch.setattr(litellm_transport.litellm, "token_counter", lambda **_: 1000)
    owner_user_id = canonical_test_user_id(f"eval-run-headroom-{uuid4().hex}")
    principal = authenticated_principal_fixture(
        user_id=owner_user_id, tenant_name=tenant, runtime_budget_context=context
    )
    database = await get_database()
    agent_id = f"eval-source-{uuid4().hex}"
    async with database.async_session_factory() as session, session.begin():
        session.add(
            Agent(
                id=agent_id,
                name=agent_id,
                is_system_agent=False,
                created_by_user_id=owner_user_id,
                llm_config={"model": "openai/gpt-5.4-mini"},
            )
        )
    if not rebuild:
        monkeypatch.setattr(evals_endpoint, "EVALUATION_CANDIDATE_CONCURRENCY_LIMIT", concurrent)
    high = ReasoningConfig.from_effort("high")
    improver_conversation = f"conv_{uuid4().hex[:12]}"
    in_flight = 0
    all_in_flight = asyncio.Event()

    async def provider_turn(*, request, current_user, evaluation: EvalChatContext, **_kwargs):
        nonlocal in_flight
        conversation_id = f"conv_{uuid4().hex[:12]}"
        usage = LLMUsageContext(budget_context=current_user.runtime_budget_context, conversation_id=conversation_id)
        token = current_auth_principal.set(current_user)
        try:
            attempt = await dispatch_admission.arm_provider_dispatch_accounting(
                tenant_id=current_user.tenant_name,
                model="openai/gpt-5.4-mini",
                usage_event_key=uuid4().hex,
                price_snapshot=captured_chat_price_snapshot(),
                charge_plan=replace(
                    _local_charge_plan("openai/gpt-5.4-mini"),
                    billing_scope_id="local-development",
                    credential_version_id="local-development",
                ),
                request_params={"messages": [{"role": "user", "content": request.message}], "max_tokens": 125000},
                context=usage,
            )
            in_flight += 1
            if rebuild and not all_in_flight.is_set():
                from agentflow_core.budget.user_reconciliation import reconcile_runs

                # Only one call fits. Queued siblings must not become holds during recovery.
                assert await reconcile_runs(
                    database.async_session_factory, authority, tenant_id=tenant, shard=fence.shard
                )
            if in_flight == concurrent:
                all_in_flight.set()
            # Holds every candidate call open until all of them run at once; a call the cap denied never arrives.
            await asyncio.wait_for(all_in_flight.wait(), timeout=30)
            in_flight -= 1
            await record(
                attempt,
                context=current_user.runtime_budget_context,
                amount=2 * call_cost if request.reasoning == high else call_cost,
                conversation_id=conversation_id,
            )
        finally:
            current_auth_principal.reset(token)
        async with database.async_session_factory() as session, session.begin():
            session.add(
                Conversation(
                    id=conversation_id,
                    owner_user_id=current_user.user_id,
                    title="Evaluation",
                    extra_metadata={},
                    origin_type="experiment",
                    origin_id=evaluation.experiment_id,
                )
            )
            session.add(
                ConversationPart(
                    id=request.message_id,
                    conversation_id=conversation_id,
                    part_type="user",
                    seq=1,
                    content=request.message,
                )
            )
        answer = (
            '{"verdict":"pass","reason":"Matches.","turns":[{"turn":1,"verdict":"pass","reason":"Matches."}]}'
            if request.response_format is not None
            else "42"
        )
        return {"conversation_id": conversation_id, "assistant_message": answer, "run_status": "completed"}

    monkeypatch.setattr(evals_endpoint, "execute_agent_chat", provider_turn)
    question_set_id = await EvaluationRunService.create_question_set(
        owner_user_id=owner_user_id,
        question_set=EvaluationQuestionSetInput(
            name="Run headroom",
            questions=[
                EvaluationQuestionInput(turns=[QuestionTurn(question=f"What is answer {n}?", expected_answer="42")])
                for n in range(3)
            ],
        ),
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(evals_endpoint.router)
    app.dependency_overrides[evals_endpoint.get_current_principal] = lambda: principal
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(
            "/evals/runs",
            headers={"Idempotency-Key": launch_idempotency_key(improver_conversation, "auto", "first")},
            json={
                "question_set_ids": [question_set_id],
                "agent_id": agent_id,
                "candidates": [
                    {"model_id": "openai/gpt-5.4-mini", "reasoning": {"mode": "omitted"}},
                    {"model_id": "openai/gpt-5.4-mini", "reasoning": {"mode": "effort", "effort": "high"}},
                ],
                "max_cost_usd": cap,
            },
        )
        assert created.status_code == 202, created.text
        run_id = created.json()["id"]
        run = await EvaluationRunService.get_run(run_id=run_id)
        assert run is not None and run.active_job_id
        async with tenant_context(tenant):
            await evals_endpoint.process_evaluation_run_job(
                job_id=run.active_job_id,
                request_payload={
                    "run_id": run_id,
                    "principal": EvaluationRunService._principal_snapshot(principal),
                    "model_policy_overlay": None,
                },
                budget_context=context.model_dump(mode="json", by_alias=True),
                tenant_id=tenant,
                user_id=owner_user_id,
            )
        detail = (await client.get(f"/evals/runs/{run_id}")).json()
        assert detail["status"] == ("completed" if completed == 6 else "failed")
        questions = detail["questions"]
    attempts = [attempt for question in questions for attempt in question["candidate_attempts"]]

    assert all_in_flight.is_set()
    assert Counter((attempt["status"], attempt["error_category"]) for attempt in attempts) == Counter(
        {("completed", None): completed, ("failed", "run_budget"): 6 - completed}
    )
    for attempt in attempts:
        judged = "not_run"
        if attempt["status"] == "completed":
            judged = "completed" if completed == 6 else "failed"
        assert [judge["status"] for judge in attempt["judge_attempts"]] == [judged]
    settled = completed * (Decimal("1.5") + int(completed == 6)) * call_cost

    async def estimate(*candidates: ReasoningConfig) -> str | None:
        follow_up = EvaluationRunCreateRequest(
            agent_id=agent_id,
            candidates=[
                EvaluationCandidateCreateRequest(model_id="openai/gpt-5.4-mini", reasoning=reasoning, label=str(index))
                for index, reasoning in enumerate(candidates)
            ],
            max_cost_usd="0.60",
            source_run_id=run_id,
            source_reuse="questions_and_judge",
        )
        preview = await ApplicationEvalImprovement(main_app).launch_preview(follow_up, principal)
        return preview["estimated_cost_usd"]

    async with tenant_context(tenant):
        if completed == 6:
            assert await estimate(ReasoningConfig()) == str(3 * 2 * call_cost)
            assert await estimate(ReasoningConfig(), high) == str(3 * (2 + 3) * call_cost)
        assert await estimate(ReasoningConfig.from_effort("low"), high) is None
        counted = await auto_launch_spend(principal, improver_conversation, "second")
    assert counted == max(Decimal(cap), settled)
    runs = RunRedisCounter(authority.redis)
    assert (await runs.read(RunCounter(fence.shard, run_id)))[1:] == (settled, 0)


@pytest.mark.usefixtures("seeded_worker_registry")
async def test_recorded_provider_charge_is_known_zero_or_unknown_through_worker_and_report(
    processing_tenant: str,
    funded_processing_tenant,
    monkeypatch,
) -> None:
    """Whether a candidate may have been charged decides failed versus unknown.

    Candidate calls run the real LiteLLM service and real funder admission against a
    real recorded OpenRouter response at the HTTP boundary; only the agent loop around
    them is scripted, persisting the outcome with the production ``_error_info`` shape.
    Catches:
    - a dispatched call answered without its charge recorded as ``failed`` at $0.00
      ``available``: money may have moved, so it is ``unknown`` and cost ``incomplete``;
    - a stream that breaks after dispatch recorded anything but ``unknown``;
    - a call refused before dispatch (no budget authority) left ``unknown`` with cost
      ``incomplete`` forever: nothing was sent, so it is ``failed`` at a known $0.00;
    - an attempt that settled one call and was then refused losing that settled cost;
    - a run comparing OpenRouter reasoning efforts of one model refused at creation, or its
      candidates dispatched without the effort each one asked for (recorded 2026-09-27);
    - an effort OpenRouter does not publish for the model accepted instead of refused.
    """
    from pathlib import Path
    from types import SimpleNamespace

    import httpx
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

    from agentflow_core.context.tool_context import current_auth_principal
    from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service
    from agentflow_core.utils.async_tasks import drain_background_tasks

    budget_context, _fence, authority = funded_processing_tenant
    recordings = Path(__file__).resolve().parents[1] / "fixtures" / "provider_responses"
    recorded = (recordings / "openrouter_deepseek_v4_flash_nonstream_tool_call.json").read_text()
    recorded_by_effort = {
        effort: (recordings / f"openrouter_deepseek_v4_flash_{effort}_nonstream_tool_call.json").read_text()
        for effort in ("high", "xhigh")
    }
    receipt = json.loads(recorded, parse_float=Decimal)["usage"]["cost"]
    receipt_by_effort = {
        effort: json.loads(body, parse_float=Decimal)["usage"]["cost"] for effort, body in recorded_by_effort.items()
    }
    settled_model = "openrouter/deepseek/deepseek-v4-flash"
    receipt_missing_model = "openrouter/openai/gpt-5.4-nano"
    refused_model = "openrouter/openai/gpt-5.4-mini"
    broken_stream_model = "openrouter/anthropic/claude-haiku-4.5"
    settled_then_refused_model = "openrouter/deepseek/deepseek-v4-pro"
    without_receipt = recorded.replace(f'"cost":{receipt},', "")
    assert without_receipt != recorded
    # Each candidate is (model, reasoning effort). Each step is one provider call:
    # "answer" returns the given recorded body, "refused" finds no budget authority,
    # "broken_stream" loses the connection after the provider has started streaming.
    plans = {
        (settled_model, None): [("answer", recorded)],
        (settled_model, "high"): [("answer", recorded_by_effort["high"])],
        (settled_model, "xhigh"): [("answer", recorded_by_effort["xhigh"])],
        (receipt_missing_model, None): [("answer", without_receipt)],
        (refused_model, None): [("refused", None)],
        (broken_stream_model, None): [("broken_stream", None)],
        (settled_then_refused_model, None): [
            ("answer", recorded.replace('"model":"deepseek/deepseek-v4-flash"', '"model":"deepseek/deepseek-v4-pro"')),
            ("refused", None),
        ],
    }

    redis_url = os.environ.get("PROVIDER_ACCOUNTING_TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
    monkeypatch.setenv("REDIS_URL", redis_url)
    monkeypatch.setattr("agentflow_core.llm.counter_redis.REDIS_URL", redis_url)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"eval-recorded-{uuid4().hex}"),
        tenant_name=processing_tenant,
        runtime_budget_context=budget_context,
    )
    await clear_default_council_models(processing_tenant)
    await get_tenant_llm_service().set_model_availability(
        processing_tenant,
        disabled_providers=[],
        # The judge model too: run creation refuses a judge the tenant has disabled.
        enabled_models=[*{model for model, _ in plans}, "openai/gpt-5.4-mini"],
        updated_by=principal.user_id,
    )
    monkeypatch.setattr(evals_endpoint, "get_execution_principal", AsyncMock(return_value=principal))
    monkeypatch.setattr(evals_endpoint, "validate_run_agent", AsyncMock())
    monkeypatch.setattr(evals_endpoint, "evaluation_judge_config", AsyncMock(return_value=("judge-agent", _JUDGE)))
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(evals_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[evals_endpoint.get_current_principal] = lambda: principal
    database = await get_database()
    agent_id = f"eval-source-{uuid4().hex}"
    async with database.async_session_factory() as session, session.begin():
        session.add(
            Agent(id=agent_id, name=agent_id, is_system_agent=False, llm_config={"model": "openai/gpt-5.4-mini"})
        )
    candidate_models: dict[str, str] = {}
    served: list[tuple[str, dict | None]] = []
    # Candidates run concurrently; the HTTP boundary and the budget authority are
    # process-wide, so one scripted provider call runs at a time.
    provider_boundary = asyncio.Lock()

    class _ConnectionLostMidStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield (
                b'data: {"id":"gen-broken","object":"chat.completion.chunk","created":1,'
                b'"model":"anthropic/claude-haiku-4.5","choices":[{"index":0,'
                b'"delta":{"role":"assistant","content":"The release"},"finish_reason":null}]}\n\n'
            )
            raise httpx.ReadError("connection lost mid-stream")

    def replay(model: str, body: str | None) -> AsyncHTTPHandler:
        def respond(request: httpx.Request) -> httpx.Response:
            served.append((model, json.loads(request.content).get("reasoning")))
            if body is None:
                return httpx.Response(
                    200, headers={"content-type": "text/event-stream"}, stream=_ConnectionLostMidStream()
                )
            return httpx.Response(200, headers={"content-type": "application/json"}, content=body.encode())

        handler = AsyncHTTPHandler()
        handler.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        return handler

    async def call_provider(
        step: str, body: str | None, *, model: str, reasoning: ReasoningConfig, message: str, context, key: str
    ) -> None:
        service = llm.LiteLLMService()
        request = {
            "messages": [{"role": "user", "content": message}],
            "model": model,
            "reasoning": reasoning,
            "temperature": 0.0,
            "max_tokens": 300,
            "tenant_id": processing_tenant,
            "context": context,
            "usage_event_key": key,
        }
        async with provider_boundary:
            handler = replay(model, body)
            monkeypatch.setattr(litellm_transport, "shared_request_client", lambda **_: handler)
            monkeypatch.setattr("agentflow_core.llm.providers.chat.get_shared_http_client", lambda: handler.client)
            if step == "refused":
                monkeypatch.setattr(funder_runtime.funder_runtime, "authority", None)
            try:
                if step == "broken_stream":
                    async for _chunk in await service.create_chat_completion(**request, stream=True):
                        pass
                    return
                await service.create_chat_completion(
                    **request,
                    stream=False,
                    tools=[
                        {
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "description": "Get the current weather for a city.",
                                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
                            },
                        }
                    ],
                )
            finally:
                monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
                await handler.client.aclose()

    async def chat(*, request, current_user, evaluation: EvalChatContext, **_kwargs):
        experiment_id = evaluation.experiment_id
        assert experiment_id is not None
        conversation_id = f"conv_{uuid4().hex[:12]}"
        root_call_id = f"call_{uuid4().hex[:12]}"
        usage_event_keys: list[str] = []
        model = candidate_models.get(experiment_id)
        failure = None
        answer = (
            '{"verdict":"pass","reason":"Matches the expected answer.",'
            '"turns":[{"turn":1,"verdict":"pass","reason":"Matches the expected answer."}]}'
        )
        async with database.async_session_factory() as session, session.begin():
            session.add(
                Conversation(
                    id=conversation_id,
                    owner_user_id=current_user.user_id,
                    title="Evaluation",
                    extra_metadata={},
                    origin_type="experiment",
                    origin_id=experiment_id,
                )
            )
        cost = Decimal("0.01")
        if model is not None:
            answer = "The release changed."
            context = SimpleNamespace(
                conversation_id=conversation_id, call_id=root_call_id, agent_id=agent_id, agent_name="MainAgent"
            )
            token = current_auth_principal.set(principal)
            try:
                for step, body in plans[(model, request.reasoning.effort)]:
                    usage_event_keys.append(f"usage_{uuid4().hex}")
                    await call_provider(
                        step,
                        body,
                        model=model,
                        reasoning=request.reasoning,
                        message=request.message,
                        context=context,
                        key=usage_event_keys[-1],
                    )
            except Exception as exc:  # noqa: BLE001 - the scripted agent loop persists any terminal failure
                failure = exc
            finally:
                current_auth_principal.reset(token)
            await drain_background_tasks(timeout=5.0)
            async with database.async_session_factory() as session:
                cost = await session.scalar(
                    text(
                        "SELECT coalesce(sum(total_cost_usd), 0) FROM llm_usage_events "
                        "WHERE usage_event_key = ANY(:keys)"
                    ),
                    {"keys": usage_event_keys},
                )
        async with database.async_session_factory() as session, session.begin():
            session.add_all(
                [
                    ConversationPart(id=request.message_id, conversation_id=conversation_id, part_type="user", seq=1),
                    ConversationRun(
                        id=f"run_{uuid4().hex}",
                        conversation_id=conversation_id,
                        message_id=request.message_id,
                        root_call_id=root_call_id,
                        user_id=current_user.user_id,
                        status="failed" if failure is not None else "completed",
                        error_info=_error_info(failure, root_call_id) if failure is not None else None,
                    ),
                    ExecutionMetric(
                        id=f"metric_{uuid4().hex}",
                        call_id=root_call_id,
                        conversation_id=conversation_id,
                        execution_type="agent",
                        total_cost=float(cost),
                        total_tokens=360,
                        duration_ms=1_000,
                        success=failure is None,
                    ),
                ]
            )
            if failure is None:
                session.add(
                    ConversationPart(
                        id=f"part_{uuid4().hex}",
                        conversation_id=conversation_id,
                        part_type="agent_text",
                        seq=2,
                        content=answer,
                        call_id=root_call_id,
                        root_call_id=root_call_id,
                    )
                )
        return {"conversation_id": conversation_id, "message_id": request.message_id, "in_progress": True}

    monkeypatch.setattr(evals_endpoint, "execute_agent_chat", chat)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        question_set = await client.post(
            "/api/v1/evals/question-sets",
            json={
                "name": "Recorded provider charge",
                "questions": [{"turns": [{"question": "What changed?", "expected_answer": "The release changed."}]}],
            },
        )
        assert question_set.status_code == 201, question_set.text
        unpublished_effort = await client.post(
            "/api/v1/evals/runs",
            headers={"Idempotency-Key": "recorded-provider-charge-unpublished-effort"},
            json={
                "question_set_ids": [question_set.json()["id"]],
                "agent_id": agent_id,
                "candidates": [{"model_id": settled_model, "reasoning": {"mode": "effort", "effort": "low"}}],
            },
        )
        created = await client.post(
            "/api/v1/evals/runs",
            headers={"Idempotency-Key": "recorded-provider-charge"},
            json={
                "question_set_ids": [question_set.json()["id"]],
                "agent_id": agent_id,
                "candidates": [
                    {
                        "model_id": model_id,
                        "reasoning": {"mode": "effort", "effort": effort} if effort else {"mode": "omitted"},
                    }
                    for model_id, effort in plans
                ],
            },
        )
        assert created.status_code == 202, created.text
        run = created.json()
        for attempt in run["questions"][0]["candidate_attempts"]:
            candidate_models[attempt["id"]] = attempt["model_id"]
        async with database.async_session_factory() as session:
            job = (
                await session.execute(
                    text(
                        "SELECT batch_jobs.id, metadata, created_by_user_id FROM batch_jobs "
                        "JOIN evaluation_runs ON evaluation_runs.active_job_id = batch_jobs.id "
                        "WHERE evaluation_runs.id = :run_id"
                    ),
                    {"run_id": run["id"]},
                )
            ).one()
        # The batch worker binds each job's tenant; the eval job clears its context on exit.
        async with tenant_context(processing_tenant):
            await evals_endpoint.process_evaluation_run_job(
                job_id=job.id,
                request_payload=_request_payload_from_job(dict(job._mapping), job.metadata),
                budget_context=job.metadata["budget_context"],
                tenant_id=processing_tenant,
                user_id=job.created_by_user_id,
            )
        finished = (await client.get(f"/api/v1/evals/runs/{run['id']}")).json()
        report = (await client.get(f"/api/v1/evals/runs/{run['id']}/report")).json()

    outcomes = {
        (attempt["model_id"], attempt["reasoning"].get("effort")): (attempt["status"], attempt["error_category"])
        for attempt in finished["questions"][0]["candidate_attempts"]
    }
    costs = {
        (candidate["model_id"], candidate["reasoning"].get("effort")): (
            candidate["cost"]["status"],
            candidate["cost"]["value"],
        )
        for candidate in report["candidates"]
    }
    assert unpublished_effort.status_code == 422, unpublished_effort.text
    assert sorted(served, key=repr) == sorted(
        [
            (settled_model, None),
            (settled_model, {"effort": "high"}),
            (settled_model, {"effort": "xhigh"}),
            (receipt_missing_model, None),
            (broken_stream_model, None),
            (settled_then_refused_model, None),
        ],
        key=repr,
    )
    assert outcomes == {
        (settled_model, None): ("completed", None),
        (settled_model, "high"): ("completed", None),
        (settled_model, "xhigh"): ("completed", None),
        (receipt_missing_model, None): ("unknown", "charge_unknown"),
        (refused_model, None): ("failed", "budget_enforcement"),
        (broken_stream_model, None): ("unknown", "charge_unknown"),
        (settled_then_refused_model, None): ("failed", "budget_enforcement"),
    }
    assert costs == {
        (settled_model, None): ("available", pytest.approx(float(receipt))),
        (settled_model, "high"): ("available", pytest.approx(float(receipt_by_effort["high"]))),
        (settled_model, "xhigh"): ("available", pytest.approx(float(receipt_by_effort["xhigh"]))),
        (receipt_missing_model, None): ("incomplete", None),
        (refused_model, None): ("available", 0.0),
        (broken_stream_model, None): ("incomplete", None),
        (settled_then_refused_model, None): ("available", pytest.approx(float(receipt))),
    }
    assert [candidate["execution_errors"] for candidate in report["candidates"]] == [
        {} if status == "completed" else {category: 1} for status, category in outcomes.values()
    ]
    # The run total is exactly the settled attempts' ledger charges; unsettled attempts stay out of it.
    attempt_costs = [
        attempt["metrics"]["cost"]
        for candidate in finished["questions"][0]["candidate_attempts"]
        for attempt in (candidate, *candidate["judge_attempts"])
    ]
    settled = [cost["value"] for cost in attempt_costs if cost["status"] == "available"]
    assert (
        report["total_cost"]["status"],
        report["total_cost"]["value"],
        report["total_cost"]["covered_attempts"],
        report["total_cost"]["total_attempts"],
    ) == ("partial", pytest.approx(sum(settled)), len(settled), len(attempt_costs))


async def test_one_model_compares_reasoning_shapes_and_unrunnable_models_are_refused_before_planning(
    monkeypatch, processing_tenant: str
) -> None:
    """Defects: duplicate model_id was rejected, so one run could not compare reasoning shapes of one model;
    a model the tenant had disabled was accepted and every planned slot then failed pre-dispatch."""
    tenant = processing_tenant
    database = await get_database()
    agent_id = f"eval-source-{uuid4().hex}"
    async with database.async_session_factory() as session, session.begin():
        session.add(
            Agent(id=agent_id, name=agent_id, is_system_agent=False, llm_config={"model": "openai/gpt-5.4-mini"})
        )
    tenant_llm = get_tenant_llm_service()
    original_policy = await tenant_llm.get_model_policy(tenant)
    candidate_model, judge_model, disabled_model = "openai/gpt-5.5", "openai/gpt-5.4-mini", "openai/gpt-5.4-nano"
    low, high = {"mode": "effort", "effort": "low"}, {"mode": "effort", "effort": "high"}
    owner_user_id = canonical_test_user_id(f"eval-reasoning-{uuid4().hex}")
    principal = authenticated_principal_fixture(user_id=owner_user_id, tenant_name=tenant)
    question_set_id: str | None = None
    conversation_ids: list[str] = []
    dispatched_reasoning: list[tuple[str | None, dict[str, object]]] = []

    async def set_enabled(model_ids: set[str]) -> None:
        await clear_default_council_models(tenant)
        # Model access an active agent selects cannot be removed; keep those models enabled.
        async with database.async_session_factory() as session:
            selected = {
                config.get("model")
                for (config,) in (await session.execute(select(Agent.llm_config).where(Agent.live())))
                if isinstance(config, dict) and isinstance(config.get("model"), str)
            }
        await tenant_llm.set_model_availability(
            tenant,
            disabled_providers=sorted(original_policy.disabled_providers),
            enabled_models=sorted(model_ids | (selected - {disabled_model})),
            updated_by=owner_user_id,
        )

    async def provider_chat(*, request, id, evaluation: EvalChatContext, **_kwargs):  # noqa: A002
        experiment_id = evaluation.experiment_id
        assert experiment_id is not None
        conversation_id = f"conv_{uuid4().hex[:12]}"
        conversation_ids.append(conversation_id)
        async with database.async_session_factory() as session, session.begin():
            session.add(
                Conversation(
                    id=conversation_id,
                    owner_user_id=owner_user_id,
                    title=request.title,
                    extra_metadata={},
                    origin_type="experiment",
                    origin_id=experiment_id,
                )
            )
        if request.response_format is not None:
            answer = (
                '{"verdict":"pass","reason":"Matches the expected answer.",'
                '"turns":[{"turn":1,"verdict":"pass","reason":"Matches the expected answer."}]}'
            )
        else:
            dispatched_reasoning.append((request.model, request.reasoning.model_dump(exclude_none=True)))
            answer = "The release changed."
        return {"conversation_id": conversation_id, "assistant_message": answer, "run_status": "completed"}

    registry = SimpleNamespace(
        get_agents_by_id=AsyncMock(return_value=SimpleNamespace(errors_by_id={}, agents_by_id={agent_id: object()})),
        get_agent_by_name=AsyncMock(
            return_value=SimpleNamespace(
                _db_agent_id="judge-agent", config=SimpleNamespace(llm_config={"model": judge_model})
            )
        ),
    )
    monkeypatch.setattr(evals_endpoint, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(evals_endpoint, "execute_agent_chat", provider_chat)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(evals_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[evals_endpoint.get_current_principal] = lambda: principal

    async def owner_row_counts() -> tuple[int, int]:
        async with database.async_session_factory() as session:
            runs = await session.scalar(
                text("SELECT count(*) FROM evaluation_runs WHERE owner_user_id = :owner"), {"owner": owner_user_id}
            )
            jobs = await session.scalar(
                text("SELECT count(*) FROM batch_jobs WHERE created_by_user_id = :owner"), {"owner": owner_user_id}
            )
        return runs, jobs

    try:
        question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=owner_user_id,
            question_set=EvaluationQuestionSetInput(
                name="Reasoning comparison",
                questions=[
                    EvaluationQuestionInput(
                        turns=[QuestionTurn(question="What changed?", expected_answer="The release changed.")]
                    )
                ],
            ),
        )
        await set_enabled(set(original_policy.enabled_models) - {disabled_model})
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            refused = await client.post(
                "/api/v1/evals/runs",
                headers={"Idempotency-Key": "disabled-model"},
                json={
                    "question_set_ids": [question_set_id],
                    "agent_id": agent_id,
                    "candidates": [
                        {"model_id": candidate_model, "reasoning": low},
                        {"model_id": disabled_model, "reasoning": low},
                        {"model_id": disabled_model, "reasoning": high},
                    ],
                },
            )
            assert refused.status_code == 422
            assert [item["model_id"] for item in refused.json()["detail"]["models"]] == [disabled_model]
            assert await owner_row_counts() == (0, 0)

            created = await client.post(
                "/api/v1/evals/runs",
                headers={"Idempotency-Key": "reasoning-shapes"},
                json={
                    "question_set_ids": [question_set_id],
                    "agent_id": agent_id,
                    "candidates": [
                        {"model_id": candidate_model, "reasoning": low},
                        {"model_id": candidate_model, "reasoning": high},
                    ],
                },
            )
            assert created.status_code == 202
            run_id = created.json()["id"]
            run = await EvaluationRunService.get_run(run_id=run_id)
            assert run is not None and run.active_job_id
            ownership = await mark_processing(run.active_job_id)
            assert ownership is not None
            await evals_endpoint.execute_evaluation_run(
                run_id=run_id,
                current_user=principal,
                pending_items=await job_store.get_pending_items(run.active_job_id, limit=10),
                ownership=ownership,
            )
            assert await mark_completed(ownership)
            assert sorted(dispatched_reasoning, key=lambda item: str(item[1])) == [
                (candidate_model, high),
                (candidate_model, low),
            ]

            report = (await client.get(f"/api/v1/evals/runs/{run_id}/report")).json()
            assert [
                (
                    candidate["candidate_position"],
                    candidate["model_id"],
                    candidate["reasoning"]["effort"],
                    candidate["passed_attempts"],
                )
                for candidate in report["candidates"]
            ] == [(0, candidate_model, "low", 1), (1, candidate_model, "high", 1)]

            high_attempt = next(
                attempt
                for attempt in (await client.get(f"/api/v1/evals/runs/{run_id}")).json()["questions"][0][
                    "candidate_attempts"
                ]
                if attempt["reasoning"]["effort"] == "high"
            )
            rerun = await client.post(
                f"/api/v1/evals/runs/{run_id}/candidate-attempts/{high_attempt['id']}/rerun",
                headers={"Idempotency-Key": "rerun-high"},
            )
            assert rerun.status_code == 202
            rerun_attempt = max(
                rerun.json()["questions"][0]["candidate_attempts"], key=lambda attempt: attempt["attempt_number"]
            )
            assert (
                rerun_attempt["candidate_position"],
                rerun_attempt["attempt_number"],
                rerun_attempt["reasoning"]["effort"],
            ) == (1, 2, "high")
            rerun_job_id = (await EvaluationRunService.get_run(run_id=run_id)).active_job_id
            rerun_ownership = await mark_processing(rerun_job_id)
            assert rerun_ownership is not None
            await evals_endpoint.execute_evaluation_run(
                run_id=run_id,
                current_user=principal,
                pending_items=await job_store.get_pending_items(rerun_job_id, limit=10),
                ownership=rerun_ownership,
            )
            assert await mark_completed(rerun_ownership)
            assert dispatched_reasoning[-1] == (candidate_model, high)

            question_rerun = await client.post(
                f"/api/v1/evals/runs/{run_id}/questions/{run.questions[0].id}/rerun",
                headers={"Idempotency-Key": "rerun-question"},
            )
            assert question_rerun.status_code == 202
            assert [
                (attempt["candidate_position"], attempt["attempt_number"], attempt["reasoning"]["effort"])
                for attempt in question_rerun.json()["questions"][0]["candidate_attempts"]
                if attempt["status"] == "pending"
            ] == [(0, 2, "low"), (1, 3, "high")]
            question_job_id = (await EvaluationRunService.get_run(run_id=run_id)).active_job_id
            question_ownership = await mark_processing(question_job_id)
            assert question_ownership is not None
            await evals_endpoint.execute_evaluation_run(
                run_id=run_id,
                current_user=principal,
                pending_items=await job_store.get_pending_items(question_job_id, limit=10),
                ownership=question_ownership,
            )
            assert await mark_completed(question_ownership)

            await set_enabled(set(original_policy.enabled_models) - {disabled_model, candidate_model})
            refused_rerun = await client.post(
                f"/api/v1/evals/runs/{run_id}/candidate-attempts/{high_attempt['id']}/rerun",
                headers={"Idempotency-Key": "rerun-disabled"},
            )
            assert refused_rerun.status_code == 422
            assert [item["model_id"] for item in refused_rerun.json()["detail"]["models"]] == [candidate_model]
            assert await owner_row_counts() == (1, 3)
            final = await EvaluationRunService.get_run(run_id=run_id)
            assert final is not None and final.status == "completed"
            assert len(final.questions[0].candidate_attempts) == 5
    finally:
        async with database.async_session_factory() as session, session.begin():
            await session.execute(delete(Agent).where(Agent.id == agent_id))
            await session.execute(
                text("DELETE FROM batch_jobs WHERE created_by_user_id = :owner"), {"owner": owner_user_id}
            )
            await session.execute(
                text("DELETE FROM evaluation_runs WHERE owner_user_id = :owner"), {"owner": owner_user_id}
            )
            if conversation_ids:
                await session.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
            if question_set_id is not None:
                await session.execute(
                    text("DELETE FROM evaluation_question_sets WHERE id = :question_set_id"),
                    {"question_set_id": question_set_id},
                )
        await close_database()
        set_current_tenant(None)


_LINK_QUESTION = "Share this conversation link."
_SEARCH_QUESTION = "Search this conversation for the word ready."
# Providers (e.g. Kimi via OpenRouter) repeat tool-call ids across conversations; every candidate reuses this one.
_REUSED_TOOL_CALL_ID = "call_0"


class _SharingScriptedLLM(MockLLMService):
    """Each candidate calls one live tool that reads its own conversation as the acting principal, and every provider
    call records the budget actor that admission would charge it to."""

    def __init__(self) -> None:
        super().__init__()
        self.budget_actors: list[str] = []

    async def create_chat_completion(self, *args, context=None, **kwargs):
        self.budget_actors.append(_budget_context_for_provider_attempt(context).actor_subject.subject_id)
        return await super().create_chat_completion(*args, context=context, **kwargs)

    def _get_intelligent_response(self, messages, tools):
        user_text = "\n".join(str(message.get("content")) for message in messages if message.get("role") == "user")
        if JUDGE_INSTRUCTIONS.splitlines()[0] in user_text:
            return json.dumps(
                {
                    "verdict": "pass",
                    "reason": "The answer matches.",
                    "turns": [{"turn": 1, "verdict": "pass", "reason": "The answer matches."}],
                }
            ), None
        if any(message.get("role") == "tool" for message in messages):
            return "ready", None
        tool, arguments = ("search_current_conversation", {"query": "ready"})
        return None, [
            SimpleNamespace(
                id=_REUSED_TOOL_CALL_ID, function=SimpleNamespace(name=tool, arguments=json.dumps(arguments))
            )
        ]


@pytest.mark.prepared_catalog("OPENAI_API_KEY")
async def test_evaluations_are_shared_by_every_user_of_the_tenant(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a tenant user cannot list, read, report on, open the conversations of, or rerun a run someone else
    launched; when a rerun is acted or funded by the launcher instead of the user who asked for it, or takes the run
    away from its launcher; when a user of another tenant can see or act on any of it; when a non-admin can change
    someone else's question set or a tenant admin cannot; when a candidate or judge conversation is owned by a person,
    is not shared read-only with the tenant, or shows up in anyone's conversation list, search or counts; when an
    environment question replaces the human launcher's native ownership; when a candidate's own tools lose access
    to its conversation; or when a tool-call id the provider reuses across candidates prevents a later candidate's
    rows from being recorded."""
    db = await get_database()
    agent = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
    assert agent is not None
    monkeypatch.setenv("AGENTFLOW_WEB_BASE_URL", "https://app.agentflow.test")
    llm = _SharingScriptedLLM()
    ServiceRegistry.register("llm_service", llm)
    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", DatabaseBackedRegistry(cache_enabled=False))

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

    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(evals_endpoint.router, prefix="/api/v1")
    app.include_router(conversations_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[get_current_principal] = current_principal
    evaluation_owner = EVALUATION_SERVICE_IDENTITY.user_id
    other_tenant = f"eval-sharing-{uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    await clone_migrated_tenant(other_tenant)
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
        outsider = tenant_user("outsider", other_tenant)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            control = await client.post("/api/v1/conversations", json={"title": "ready control"})
            assert control.status_code == 200, control.text
            control_id = control.json()["conversation"]["id"]
            question_set_ids = []
            for eval_environment, question, expected in (
                ("generic", _LINK_QUESTION, "A conversation link."),
                (None, _SEARCH_QUESTION, "ready"),
            ):
                response = await client.post(
                    "/api/v1/evals/question-sets",
                    json={
                        "name": f"Sharing {uuid4().hex}",
                        "eval_environment": eval_environment,
                        "questions": [
                            {
                                "tool_effects_mode": "live",
                                "turns": [{"question": question, "expected_answer": expected}],
                            }
                        ],
                    },
                )
                assert response.status_code == 201, response.text
                question_set_ids.append(response.json()["id"])
            response = await client.post(
                "/api/v1/evals/runs",
                headers={"Idempotency-Key": f"sharing-{uuid4().hex}"},
                json={
                    "name": "Shared baseline",
                    "question_set_ids": question_set_ids,
                    "agent_id": agent.id,
                    "candidates": [{"model_id": "openai/gpt-5.4-mini", "reasoning": {"mode": "omitted"}}],
                },
            )
            assert response.status_code == 202, response.text
            assert response.json()["name"] == "Shared baseline"
            run_id = response.json()["id"]
            launched = await process_active_job(client)
            assert launched["name"] == "Shared baseline"
            launch_budget_actors = set(llm.budget_actors)
            llm.budget_actors.clear()

            caller["principal"] = teammate
            listed_runs = (await client.get("/api/v1/evals/runs")).json()["runs"]
            assert next(item for item in listed_runs if item["id"] == run_id)["name"] == "Shared baseline"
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
            edit = {
                "name": "Edited",
                "questions": [{"turns": [{"question": _SEARCH_QUESTION, "expected_answer": "ready"}]}],
            }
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
        # /evals lists the whole tenant's evaluation conversations, including other tests' rows.
        assert (
            sorted(item["id"] for item in evals_route.json()["conversations"] if item["id"] in evaluation_ids)
            == evaluation_ids
        )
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
                        ConversationPart.conversation_id.in_(evaluation_ids),
                        ConversationPart.call_id == _REUSED_TOOL_CALL_ID,
                        ConversationPart.part_type == "tool_response",
                    )
                )
            ).all()

        assert stored_run_owner == launcher.user_id
        assert owners == dict.fromkeys(evaluation_ids, evaluation_owner)
        readers = {conversation_id: set() for conversation_id in evaluation_ids}
        for conversation_id, grantee_id, access_level in grants:
            readers[conversation_id].add((grantee_id, access_level))
        # Native ownership stays with the human caller, including environment-backed questions.
        assert actors == {
            conversation_id: teammate.user_id if conversation_id in rerun_ids else launcher.user_id
            for conversation_id in evaluation_ids
        }
        # The tenant reads every evaluation; the principal that ran the turns is its editor and sends its later turns.
        assert readers == {
            conversation_id: {(evaluation_owner, "owner"), ("*", "viewer"), (actors[conversation_id], "editor")}
            for conversation_id in evaluation_ids
        }
        # Each candidate's live tool reads its own conversation as the acting principal, through the tenant grant.
        tool_reads = {
            conversation_id: (
                tool_name,
                status,
                re.findall(r' id="([^"]+)"', output["result"]),
            )
            for conversation_id, tool_name, status, output in tool_results
        }
        assert tool_reads == {
            environment_id: ("search_current_conversation", "completed", [environment_id]),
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
            return json.dumps(
                {
                    "verdict": "pass",
                    "reason": "The answer is 42.",
                    "turns": [{"turn": 1, "verdict": "pass", "reason": "The answer is 42."}],
                }
            ), None
        return "42", None

    async def create_response(self, messages, model, temperature, stream=True, context=None, **kwargs):
        label, slow = self._label(messages)
        self.requests.append(label)
        attempt = await dispatch_admission.arm_provider_dispatch_accounting(
            tenant_id=get_tenant_id(),
            model="openai/gpt-5.4-mini",
            usage_event_key=uuid4().hex,
            price_snapshot=captured_chat_price_snapshot(),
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


@pytest.mark.prepared_catalog("OPENAI_API_KEY")
async def test_cancelled_run_stops_dispatch_keeps_results_and_survives_worker_restart(
    funded_processing_tenant, monkeypatch
) -> None:
    """Fails when cancelling a run lets it keep paying: when a not-yet-started slot is dispatched, an in-flight
    candidate's provider call is not stopped (an eval-environment candidate, a chat whose
    conversation is recorded only after the cancel, a chat cancelled by another user of the tenant), completed
    results are lost, a rerun reopens the run, a generic job cancel strands it, or a restarted worker resumes it.
    Holds must end as exactly the ceilings of the calls cancelled mid-flight."""
    from agentflow_core.config import settings as config

    context, fence, authority = funded_processing_tenant
    tenant = get_current_tenant()
    # Cancellation delivery and run completion callbacks cross requests through Redis, as deployed.
    if not _CONFIGURED_REDIS_URL:
        pytest.fail("REDIS_URL is required for evaluation cancellation integration tests")
    monkeypatch.setenv("REDIS_URL", _CONFIGURED_REDIS_URL)
    monkeypatch.setattr(config.settings, "REDIS_URL", _CONFIGURED_REDIS_URL)
    await redis_pool.close_shared_redis()
    database = await get_database()
    agent = await AgentDefinitionStore(database).get_agent_by_name("MainAgent")
    assert agent is not None
    monkeypatch.setattr(evals_endpoint, "EVALUATION_CANDIDATE_CONCURRENCY_LIMIT", 2)
    monkeypatch.setattr(litellm_transport.litellm, "token_counter", lambda **_: 1000)
    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", DatabaseBackedRegistry(cache_enabled=False))
    provider = _SlowProviderLLM(("Q1", "Q2", "Q3", "Q4", "Q5"))
    ServiceRegistry.register("llm_service", provider)
    owner = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"eval-cancel-{uuid4().hex}"), tenant_name=tenant, runtime_budget_context=context
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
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
            ("generic", ["Q3: answer slowly, what is six times seven?", "Q4: what is six times seven?"]),
        ):
            response = await client.post(
                "/api/v1/evals/question-sets",
                json={
                    "name": f"Cancellation {uuid4().hex}",
                    "eval_environment": eval_environment,
                    "questions": [
                        {"turns": [{"question": question, "expected_answer": "42"}]} for question in questions
                    ],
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

        # Two slots: Q1 and Q2 are claimed. Q2 hangs at the provider; once Q1 and its judge finish, the freed
        # slot claims the environment's Q3, which hangs too, while Q2 is still in flight.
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

        async def window_in_flight() -> bool:
            run = (await client.get(f"/api/v1/evals/runs/{run_id}")).json()
            q1, q2, _, _ = (question["candidate_attempts"][0] for question in run["questions"])
            return (
                q1["judge_attempts"][0]["status"] == "completed"
                and q2["conversation_id"] is not None
                and sorted(provider.requests) == ["candidate:Q1", "candidate:Q2", "candidate:Q3", "judge:Q1"]
            )

        await _eventually(window_in_flight)
        cancelled = await client.post(f"/api/v1/evals/runs/{run_id}/cancel")
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"
        cancel_committed.set()
        await asyncio.wait_for(worker, timeout=30)

        run = (await client.get(f"/api/v1/evals/runs/{run_id}")).json()
        pass_verdict = {"verdict": "pass", "reason": "The answer is 42.", "method": "model"}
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
        # The run total is Q1's exact settled spend; the two cancelled in-flight candidates stay out of it.
        question_costs = [question["total_cost"] for question in report["questions"]]
        assert (
            report["total_cost"]["status"],
            report["total_cost"]["value"],
            report["total_cost"]["covered_attempts"],
            report["total_cost"]["total_attempts"],
        ) == (
            "partial",
            question_costs[0]["value"],
            sum(cost["covered_attempts"] for cost in question_costs),
            sum(cost["total_attempts"] for cost in question_costs),
        )
        assert [(cost["covered_attempts"], cost["total_attempts"]) for cost in question_costs] == [
            (2, 2),
            (1, 2),
            (1, 2),
            (2, 2),
        ]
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
                "questions": [
                    {"turns": [{"question": "Q5: answer slowly, what is six times seven?", "expected_answer": "42"}]}
                ],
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
        async with tenant_context(tenant):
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
    # Environment-backed calls use synthetic business data while the human launcher funds every candidate.
    assert (owner_settled, owner_held) == (Decimal("0.50"), held("candidate:Q2", "candidate:Q3", "candidate:Q5"))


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
        self.dropped_attempt: ProviderDispatchAttempt | None = None

    @staticmethod
    def _is_judge(messages) -> bool:
        user_text = "\n".join(str(message.get("content")) for message in messages if message.get("role") == "user")
        return JUDGE_INSTRUCTIONS.splitlines()[0] in user_text

    def _get_intelligent_response(self, messages, tools):
        if self._is_judge(messages):
            return json.dumps(
                {
                    "verdict": "pass",
                    "reason": "The answer matches.",
                    "turns": [{"turn": 1, "verdict": "pass", "reason": "The answer matches."}],
                }
            ), None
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
            raise UserBudgetLimitReached()
        attempt = await dispatch_admission.arm_provider_dispatch_accounting(
            tenant_id=get_tenant_id(),
            model=_ANSWERING_MODEL,
            usage_event_key=uuid4().hex,
            price_snapshot=captured_chat_price_snapshot(),
            charge_plan=replace(
                _local_charge_plan(_ANSWERING_MODEL),
                billing_scope_id="local-development",
                credential_version_id="local-development",
            ),
            request_params={"messages": [{"role": "user", "content": "metered"}], "max_tokens": 1000},
            context=context,
        )
        if not judge and model == _DROPPED_MODEL:
            self.dropped_attempt = attempt
            raise httpx.ReadError("connection lost after dispatch")
        label = "judge" if judge else model
        amount, input_tokens, output_tokens, cached_tokens, reasoning_tokens = (
            _JUDGE_RECEIPT if judge else _CANDIDATE_RECEIPTS[self.settled_calls[label]]
        )
        self.settled_calls[label] += 1
        assert await usage_recording.record_llm_usage_event(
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


@pytest.mark.prepared_catalog("OPENAI_API_KEY")
async def test_run_detail_reports_each_attempts_own_cost_time_tokens_and_tool_calls(
    funded_processing_tenant, monkeypatch
) -> None:
    """Fails when the run detail does not give every candidate and judge attempt its own exact measures from its own
    conversation: settled ledger cost and tokens, root execution time, provider and tool call counts, and run times.
    Catches an unsettled call reported as a cost (or as 0) instead of incomplete with its retained hold, a refusal
    before dispatch reported as anything but a known $0, a judge's spend folded into its candidate, and a query per
    attempt."""
    from agentflow_core.config import settings as config

    context, _fence, _authority = funded_processing_tenant
    tenant = get_current_tenant()
    # Run completion callbacks cross requests through Redis, as deployed.
    if not _CONFIGURED_REDIS_URL:
        pytest.fail("REDIS_URL is required for evaluation run integration tests")
    monkeypatch.setenv("REDIS_URL", _CONFIGURED_REDIS_URL)
    monkeypatch.setattr(config.settings, "REDIS_URL", _CONFIGURED_REDIS_URL)
    await redis_pool.close_shared_redis()
    database = await get_database()
    agent = await AgentDefinitionStore(database).get_agent_by_name("MainAgent")
    assert agent is not None
    monkeypatch.setattr(litellm_transport.litellm, "token_counter", lambda **_: 1000)
    # Usage rows land when the outbox is drained below, not from a background task racing the reads.
    monkeypatch.setattr(outbox_service, "schedule_outbox_apply", lambda *_args: None)
    monkeypatch.setattr(usage_recording, "schedule_outbox_apply", lambda *_args: None)
    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", DatabaseBackedRegistry(cache_enabled=False))
    provider = _MeteredProviderLLM()
    ServiceRegistry.register("llm_service", provider)
    owner = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"eval-metrics-{uuid4().hex}"),
        tenant_name=tenant,
        runtime_budget_context=context,
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(evals_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[get_current_principal] = lambda: owner

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        question_set = await client.post(
            "/api/v1/evals/question-sets",
            json={
                "name": f"Attempt metrics {uuid4().hex}",
                "questions": [
                    {"tool_effects_mode": "live", "turns": [{"question": _SEARCH_QUESTION, "expected_answer": "ready"}]}
                ],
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
            row.started_at.isoformat().replace("+00:00", "Z"),
            row.completed_at.isoformat().replace("+00:00", "Z"),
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

    # A provider receipt can arrive after the candidate failed. Recover its exact charge without
    # changing the candidate outcome or fabricating a judge result (live smoke regression, 2026-10-10).
    assert provider.dropped_attempt is not None
    await _settle(provider.dropped_attempt, dropped["conversation_id"], "0.0178")
    await _deliver_usage()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        recovered = (await client.get(f"/api/v1/evals/runs/{run_id}")).json()
        report = (await client.get(f"/api/v1/evals/runs/{run_id}/report")).json()
    recovered_attempt = next(
        attempt for attempt in recovered["questions"][0]["candidate_attempts"] if attempt["id"] == dropped["id"]
    )
    assert recovered_attempt["status"] == "unknown"
    assert recovered_attempt["metrics"]["cost"]["status"] == "available"
    assert recovered_attempt["metrics"]["cost"]["value"] == 0.0178
    assert recovered_attempt["metrics"]["held_usd"] is None
    assert recovered_attempt["judge_attempts"][0]["status"] == "not_run"
    recovered_candidate = next(
        candidate for candidate in report["candidates"] if candidate["model_id"] == _DROPPED_MODEL
    )
    assert recovered_candidate["planned_task_success"]["value"] == 0
    assert recovered_candidate["scoring_coverage"]["value"] == 0
