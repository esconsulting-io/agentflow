"""Recorded runs on a model the catalog no longer carries stay readable, and reusing them is refused cleanly."""

from __future__ import annotations

from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import delete, text

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import agent_lab, agent_lab_session_state, evaluation_configurations
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.database.migration_models import Agent, Conversation
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.llm.model_registry import get_model_spec
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.test_evaluation_bulk_actions import _ScriptedProvider, evaluation_harness

pytestmark = [pytest.mark.integration, pytest.mark.database]

RETIRED = "anthropic/claude-sonnet-4-20250514"


def _client(principal, *routers) -> AsyncClient:
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    for router in routers:
        app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_current_principal] = lambda: principal
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_lab_session_whose_history_names_a_retired_model_lists_and_opens(processing_tenant) -> None:
    assert get_model_spec(RETIRED) is None
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"lab-retired-{uuid4().hex}"), tenant_name=processing_tenant
    )
    agent_id = f"lab-retired-{uuid4().hex}"
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        session.add(
            Agent(
                id=agent_id,
                name=agent_id,
                is_system_agent=False,
                llm_config={"model": "anthropic/claude-sonnet-5-5"},
            )
        )
    session_id = None
    try:
        async with _client(principal, agent_lab.router) as client:
            created = await client.post("/api/v1/agent-lab/sessions", json={"candidate_ids": [agent_id]})
            assert created.status_code == 201, created.text
            session_id = created.json()["id"]
            candidate_id = created.json()["candidates"][0]["id"]
            # A response recorded while the model was still in the catalog.
            await agent_lab_session_state._persist_agent_lab_message(
                session_id=session_id,
                message_id=f"labmsg_{uuid4().hex}",
                prompt="Summarize the account",
                stored_responses=[
                    agent_lab.AgentLabStoredMessageResponse.model_validate(
                        {
                            "candidate_id": candidate_id,
                            "message_id": f"{candidate_id}_0",
                            "runtime_overrides": {"model": RETIRED, "max_tokens": 2000},
                        }
                    )
                ],
            )

            listed = await client.get("/api/v1/agent-lab/sessions")
            opened = await client.get(f"/api/v1/agent-lab/sessions/{session_id}")
    finally:
        async with db.async_session_factory() as session, session.begin():
            if session_id is not None:
                await session.execute(delete(Conversation).where(Conversation.owner_user_id == principal.user_id))
            await session.execute(delete(Agent).where(Agent.id == agent_id))

    assert listed.status_code == 200, listed.text
    assert session_id in {item["id"] for item in listed.json()["sessions"]}
    assert opened.status_code == 200, opened.text
    [message] = opened.json()["messages"]
    recorded = message["responses"][0]["runtime_overrides"]
    assert (recorded["model"], recorded["max_tokens"]) == (RETIRED, 2000)


@pytest.fixture
async def retired_model_harness(funded_processing_tenant, monkeypatch):
    async for bulk, database in evaluation_harness(funded_processing_tenant, monkeypatch, _ScriptedProvider(("Q1",))):
        yield bulk, database, funded_processing_tenant[0]


async def test_adopting_a_configuration_recorded_on_a_retired_model_is_refused(retired_model_harness) -> None:
    bulk, database, budget_context = retired_model_harness
    created = await bulk.run(["Q1: six times seven?"])
    run_id = created["id"]
    finished = await bulk.process(run_id)
    assert finished["status"] == "completed", finished
    # The run's answers were recorded on a model that has since left the catalog.
    attempt_ids = [attempt["id"] for question in finished["questions"] for attempt in question["candidate_attempts"]]
    async with database.async_session_factory() as session, session.begin():
        await session.execute(
            text("UPDATE evaluation_candidate_attempts SET model_id = :model WHERE id = ANY(:ids)"),
            {"model": RETIRED, "ids": attempt_ids},
        )
    run = await EvaluationRunService.get_run(run_id=run_id)
    admin = authenticated_principal_fixture(
        user_id=run.owner_user_id,
        tenant_name=get_current_tenant(),
        runtime_budget_context=budget_context,
        token_scopes=("agentflow:admin",),
    )
    async with _client(admin, evaluation_configurations.router) as client:
        response = await client.post(
            f"/api/v1/evals/runs/{run_id}/configurations/0/adopt", json={"name": f"Adopted {uuid4().hex[:8]}"}
        )

    assert response.status_code == 422, response.text
    reason = f"Model '{RETIRED}' is no longer in the model catalog."
    assert response.json()["detail"] == {
        "message": f"Evaluation models cannot run for this tenant: {RETIRED}: {reason}",
        "models": [{"model_id": RETIRED, "reason": reason}],
    }
