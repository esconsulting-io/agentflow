"""PostgreSQL coverage for the judge model and reasoning a run is created with."""

from __future__ import annotations

import json
import os
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select, text

from app.endpoints import evals as evals_endpoint
from app.middleware.auth0_middleware import get_current_principal
from framework.agents import shared_registry
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.batch.job_store import get_status, parse_metadata_dict
from framework.budget.context import BudgetSubject
from framework.budget.providers import tenant_budget_context
from framework.database.connection import get_database, set_current_tenant
from framework.database.migration_models import Conversation
from framework.evals.judge_input import JUDGE_INSTRUCTIONS
from framework.llm.model_registry import ReasoningConfig
from framework.services import ServiceRegistry
from framework.services.evaluation_run_service import EvaluationRunService
from framework.workers.batch_worker import _request_payload_from_job
from scripts.sync_system_catalog import register_runtime_catalog_modules
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database]


class _JudgeWireLLM(MockLLMService):
    """The provider boundary: records the model and reasoning every judge call is sent with."""

    def __init__(self) -> None:
        super().__init__()
        self.judge_calls: list[tuple[str, ReasoningConfig | None]] = []

    async def create_chat_completion(self, *args, **kwargs):
        if kwargs.get("response_format") is not None:
            self.judge_calls.append((kwargs["model"], kwargs.get("reasoning")))
        return await super().create_chat_completion(*args, **kwargs)

    def _get_intelligent_response(self, messages, tools):
        user_text = "\n".join(str(message.get("content")) for message in messages if message.get("role") == "user")
        if JUDGE_INSTRUCTIONS.splitlines()[0] in user_text:
            return json.dumps(
                {
                    "verdict": "pass",
                    "reason": "The answer is 42.",
                    "turns": [{"turn": 1, "verdict": "pass", "reason": "The answer is 42."}],
                }
            ), None
        return "42", None


async def test_run_judge_dispatches_every_judge_attempt_and_rerun_and_is_reported(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a run's requested judge model or reasoning is not what every judge call sends (first attempts,
    judge reruns and candidate reruns alike), when an omitted judge does not send the judge agent's configured model
    and reasoning, or when the run, runs list, report or preflight do not expose the judge the run uses."""
    register_runtime_catalog_modules()
    registry = DatabaseBackedRegistry(cache_enabled=False)
    monkeypatch.setattr(shared_registry, "_agent_registry", registry)
    await registry.ensure_tenant_ready()
    db = await get_database()
    judge_agent = await db.get_agent_by_name("EvaluationJudgeAgent")
    assert judge_agent is not None
    original_judge_config = dict(judge_agent.llm_config)
    await db.update_agent(
        judge_agent.id,
        {"llm_config": {"model": "openai/gpt-5.4-mini", "reasoning": {"mode": "effort", "effort": "low"}}},
    )
    agent = await db.get_agent_by_name("MainAgent")
    assert agent is not None
    monkeypatch.setattr(evals_endpoint, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    llm = _JudgeWireLLM()
    ServiceRegistry.register("llm_service", llm)

    tenant = os.environ["TENANT"]
    user_id = canonical_test_user_id(f"eval-judge-{uuid4().hex}")
    principal = authenticated_principal_fixture(
        user_id=user_id,
        tenant_name=tenant,
        runtime_budget_context=tenant_budget_context(tenant).model_copy(
            update={"actor_subject": BudgetSubject(provider="default", subject_type="user", subject_id=user_id)}
        ),
    )

    async def current_principal():
        set_current_tenant(tenant)
        return principal

    app = FastAPI()
    app.include_router(evals_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[get_current_principal] = current_principal
    requested = {
        "model_id": "openai/gpt-5.4",
        "reasoning": {"mode": "effort", "effort": "high", "reasoning_budget_tokens": None},
    }
    # EvaluationJudgeAgent's llm_config.
    configured = {
        "model_id": "openai/gpt-5.4-mini",
        "reasoning": {"mode": "effort", "effort": "low", "reasoning_budget_tokens": None},
    }

    async def process_active_job(client: AsyncClient, run_id: str) -> dict:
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
        return response.json()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            question_set = await client.post(
                "/api/v1/evals/question-sets",
                json={
                    "name": f"Judge {uuid4().hex}",
                    "questions": [{"turns": [{"question": "6 x 7?", "expected_answer": "42"}]}],
                },
            )
            assert question_set.status_code == 201, question_set.text
            body = {
                "question_set_ids": [question_set.json()["id"]],
                "agent_id": agent.id,
                "candidates": [{"model_id": "openai/gpt-5.4-mini", "reasoning": {"mode": "omitted"}}],
            }

            preflights = [
                (await client.post("/api/v1/evals/runs/preflight", json=body | extra)).json()["judge"]
                for extra in ({"judge": requested}, {})
            ]
            assert preflights == [requested, configured]

            created = await client.post(
                "/api/v1/evals/runs", headers={"Idempotency-Key": uuid4().hex}, json=body | {"judge": requested}
            )
            assert created.status_code == 202, created.text
            run_id = created.json()["id"]
            finished = await process_active_job(client, run_id)
            (attempt,) = finished["questions"][0]["candidate_attempts"]
            (judge,) = attempt["judge_attempts"]
            assert (attempt["status"], judge["status"], judge["verdict"]["verdict"]) == (
                "completed",
                "completed",
                "pass",
            )

            judge_rerun = await client.post(
                f"/api/v1/evals/runs/{run_id}/judge-attempts/{judge['id']}/rerun",
                headers={"Idempotency-Key": uuid4().hex},
            )
            assert judge_rerun.status_code == 202, judge_rerun.text
            await process_active_job(client, run_id)
            candidate_rerun = await client.post(
                f"/api/v1/evals/runs/{run_id}/candidate-attempts/{attempt['id']}/rerun",
                headers={"Idempotency-Key": uuid4().hex},
            )
            assert candidate_rerun.status_code == 202, candidate_rerun.text
            rerun = await process_active_job(client, run_id)

            default_run = await client.post("/api/v1/evals/runs", headers={"Idempotency-Key": uuid4().hex}, json=body)
            assert default_run.status_code == 202, default_run.text
            default_run_id = default_run.json()["id"]
            await process_active_job(client, default_run_id)

            high = ReasoningConfig(mode="effort", effort="high")
            assert llm.judge_calls == [
                ("openai/gpt-5.4", high),
                ("openai/gpt-5.4", high),
                ("openai/gpt-5.4", high),
                ("openai/gpt-5.4-mini", ReasoningConfig(mode="effort", effort="low")),
            ]
            judges = [
                judge for attempt in rerun["questions"][0]["candidate_attempts"] for judge in attempt["judge_attempts"]
            ]
            assert [(judge["model_id"], judge["status"]) for judge in judges] == [("openai/gpt-5.4", "completed")] * 3
            async with db.async_session_factory() as session:
                titles = set(
                    await session.scalars(
                        select(Conversation.title).where(
                            Conversation.id.in_([judge["conversation_id"] for judge in judges])
                        )
                    )
                )
            assert titles == {"Judge · openai/gpt-5.4 · high"}

            listed = {run["id"]: run["judge"] for run in (await client.get("/api/v1/evals/runs")).json()["runs"]}
            reports = [
                (await client.get(f"/api/v1/evals/runs/{rid}/report")).json()["judge"]
                for rid in (run_id, default_run_id)
            ]
            assert (rerun["judge"], listed[run_id], listed[default_run_id], reports) == (
                requested,
                requested,
                configured,
                [requested, configured],
            )
    finally:
        async with db.async_session_factory() as session, session.begin():
            owner = {"owner": user_id}
            await session.execute(
                text(
                    """
                    DELETE FROM conversations WHERE id IN (
                        SELECT candidate.conversation_id FROM evaluation_candidate_attempts AS candidate
                        JOIN evaluation_questions AS question ON question.id = candidate.question_id
                        JOIN evaluation_runs AS run ON run.id = question.run_id
                        WHERE run.owner_user_id = :owner
                        UNION
                        SELECT judge.conversation_id FROM evaluation_judge_attempts AS judge
                        JOIN evaluation_candidate_attempts AS candidate ON candidate.id = judge.candidate_attempt_id
                        JOIN evaluation_questions AS question ON question.id = candidate.question_id
                        JOIN evaluation_runs AS run ON run.id = question.run_id
                        WHERE run.owner_user_id = :owner
                    )
                    """
                ),
                owner,
            )
            await session.execute(text("DELETE FROM batch_jobs WHERE created_by_user_id = :owner"), owner)
            await session.execute(text("DELETE FROM evaluation_runs WHERE owner_user_id = :owner"), owner)
            await session.execute(text("DELETE FROM evaluation_question_sets WHERE owner_user_id = :owner"), owner)
        await db.update_agent(judge_agent.id, {"llm_config": original_judge_config})
