"""Reasoning reaches AgentFlow only as ``ReasoningConfig``, on real PostgreSQL.

Agent create and patch and agent chat reject a flat ``reasoning_effort`` field. Agent Lab recommendation proposals
change reasoning through the ``reasoning`` path with a ``ReasoningConfig`` value; editing a proposal with the
``reasoning_effort`` path is rejected, and approving one stores the candidate's reasoning as ``ReasoningConfig``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import json
from typing import Any
import uuid

from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa

from agentflow_core.app.endpoints import agent_lab, agents, execution as execution_routes, shared as shared_endpoint
from agentflow_core.app.endpoints.principal_guards import MACHINE_TENANT_ADMIN_SCOPE
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.migration_models import Agent
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]

EFFORT_HIGH = {"mode": "effort", "effort": "high"}


def _app(principal: Any) -> FastAPI:
    app = FastAPI()
    app.include_router(agents.router, prefix="/api/v1")
    app.include_router(agent_lab.router, prefix="/api/v1")
    app.include_router(execution_routes.router, prefix="/api/v1")
    app.dependency_overrides[agents.get_current_user] = lambda: principal
    app.dependency_overrides[agent_lab.get_current_principal] = lambda: principal
    app.dependency_overrides[execution_routes.get_current_principal] = lambda: principal
    return app


async def _stored_llm_config(agent_id: str) -> dict[str, Any]:
    async with get_async_session() as session:
        return (
            await session.execute(sa.text("SELECT llm_config FROM agents WHERE id = :id"), {"id": agent_id})
        ).scalar_one()


def _current_agent_registry() -> Any:
    try:
        return shared_endpoint.get_agent_registry()
    except RuntimeError:
        return None


@pytest_asyncio.fixture
async def reasoning_admin_client(bootstrapped_tenant: str, monkeypatch) -> AsyncIterator[tuple[httpx.AsyncClient, Any]]:
    db = await get_database()
    await bootstrap_tenant(db)
    registry = DatabaseBackedRegistry()
    monkeypatch.setattr(agents, "get_agent_registry", lambda: registry)
    previous = _current_agent_registry()
    shared_endpoint.set_agent_registry(registry)
    principal = authenticated_principal_fixture(
        user_id=f"reasoning-boundary-{uuid.uuid4().hex[:8]}",
        tenant_name=bootstrapped_tenant,
        token_scopes=(MACHINE_TENANT_ADMIN_SCOPE,),
    )
    try:
        transport = httpx.ASGITransport(app=_app(principal))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver/api/v1") as client:
            yield client, principal
    finally:
        shared_endpoint.set_agent_registry(previous)


async def _create_agent(client: httpx.AsyncClient, llm_config: dict[str, Any]) -> dict[str, Any]:
    response = await client.post(
        "/agents",
        json={
            "name": f"Boundary{uuid.uuid4().hex[:10]}",
            "description": "Reasoning boundary fixture",
            "llm_config": llm_config,
            "tool_ids": [],
            "skill_ids": [],
            "artifact_type_ids": [],
            "knowledge_base_ids": [],
            "guardrail_ids": [],
            "prompt_block_ids": [],
            "parent_ids": [],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_agent_and_chat_requests_reject_reasoning_effort(reasoning_admin_client):
    client, _principal = reasoning_admin_client
    agent = await _create_agent(client, {"model": "openai/gpt-5.4", "reasoning": EFFORT_HIGH})
    expected = {"model": "openai/gpt-5.4", "reasoning": EFFORT_HIGH}

    created = await client.post(
        "/agents",
        json={"name": f"Boundary{uuid.uuid4().hex[:10]}", "llm_config": {"reasoning_effort": "high"}},
    )
    patched = await client.patch(f"/agents/{agent['id']}", json={"llm_config": {"reasoning_effort": "none"}})
    chat = await client.post(
        f"/agents/{agent['id']}/chat",
        json={"message": "Hi", "message_id": f"up_{uuid.uuid4().hex[:12]}", "reasoning_effort": "high"},
    )

    for response in (created, patched, chat):
        assert response.status_code == 422, response.text
        assert "reasoning_effort" in response.text
    assert await _stored_llm_config(agent["id"]) == expected


async def _lab_agent(llm_config: dict[str, Any]) -> str:
    """A top-level agent stored directly with ``llm_config``."""
    db = await get_database()
    agent_id = str(uuid.uuid4())
    async with db.async_session_factory() as session, session.begin():
        session.add(
            Agent(
                id=agent_id,
                name=f"Lab{uuid.uuid4().hex[:10]}",
                description="Lab fixture",
                is_system_agent=False,
                llm_config=llm_config,
            )
        )
    return agent_id


async def _session_metadata(session_id: str) -> dict[str, Any]:
    conversation = await ConversationService.get_conversation(session_id)
    assert conversation is not None
    return conversation.metadata["agent_lab"]


async def test_agent_lab_reasoning_recommendation_applies_as_reasoning(reasoning_admin_client):
    client, principal = reasoning_admin_client
    agent_id = await _lab_agent({"model": "openai/gpt-5.4", "reasoning": EFFORT_HIGH})

    created = await client.post("/agent-lab/sessions", json={"candidate_ids": [agent_id]})
    assert created.status_code == 201, created.text
    session = created.json()
    session_id = session["id"]
    [candidate] = session["candidates"]
    assert candidate["runtime_defaults"]["reasoning"]["mode"] == "effort"
    assert candidate["runtime_defaults"]["reasoning"]["effort"] == "high"
    [stored_candidate] = (await _session_metadata(session_id))["candidates"]
    assert stored_candidate["runtime_defaults"]["reasoning"] == EFFORT_HIGH

    effort_medium = {"mode": "effort", "effort": "medium"}
    proposal = {
        "id": "proposal-1",
        "title": "Think harder",
        "hypothesis": "The answer skipped a decomposition step.",
        "changes": [{"path": "reasoning", "operation": "set", "rationale": "More reasoning.", "value": effort_medium}],
        "effective_config": {"runtime_overrides": {"reasoning": effort_medium}},
        "expected_tradeoffs": "Slower and costlier.",
    }
    payload = await _session_metadata(session_id)
    message_id = f"lab_message_{uuid.uuid4().hex[:12]}"
    lab_payload = {
        **payload,
        "source_seed": {
            "source_conversation_id": f"conv_{uuid.uuid4().hex[:12]}",
            "source_assistant_part_id": f"part_{uuid.uuid4().hex[:12]}",
            "source_user_part_id": f"part_{uuid.uuid4().hex[:12]}",
            "source_agent_id": agent_id,
        },
        "auto": {"mode": "auto", "proposals": [{"proposal": proposal, "status": "recommended"}]},
    }
    async with get_async_session() as db_session, db_session.begin():
        await db_session.execute(
            sa.text(
                "UPDATE conversations SET extra_metadata = "
                "jsonb_set(extra_metadata, '{agent_lab}', CAST(:payload AS jsonb)) WHERE id = :id"
            ),
            {"payload": json.dumps(lab_payload), "id": session_id},
        )
    await SystemEventStore.add_system_event_part(
        conversation_id=session_id,
        content="Explain the plan.",
        part_id=message_id,
        extra_metadata={"agent_lab_event": "message", "message_id": message_id, "responses": []},
    )

    listed = await client.get(f"/agent-lab/sessions/{session_id}")
    assert listed.status_code == 200, listed.text
    [listed_proposal] = listed.json()["auto"]["proposals"]
    assert listed_proposal["proposal"]["changes"][0]["path"] == "reasoning"
    assert listed_proposal["proposal"]["title"] == "Update reasoning"

    # An edit that spells the unset reasoning fields as null still matches its effective config.
    spelled_out = {**effort_medium, "reasoning_budget_tokens": None}
    edited = await client.patch(
        f"/agent-lab/sessions/{session_id}/recommendations/proposals/proposal-1",
        json={
            "proposal": {
                **listed_proposal["proposal"],
                "changes": [{**listed_proposal["proposal"]["changes"][0], "value": spelled_out}],
            },
            "revision": listed_proposal["revision"],
        },
    )
    assert edited.status_code == 200, edited.text
    [edited_proposal] = edited.json()["auto"]["proposals"]
    assert edited_proposal["proposal"]["changes"][0]["value"] == effort_medium

    legacy = await client.patch(
        f"/agent-lab/sessions/{session_id}/recommendations/proposals/proposal-1",
        json={
            "proposal": {
                **edited_proposal["proposal"],
                "changes": [
                    {"path": "reasoning_effort", "operation": "set", "rationale": "More reasoning.", "value": "medium"}
                ],
                "effective_config": {"runtime_overrides": {"reasoning_effort": "medium"}},
            },
            "revision": edited_proposal["revision"],
        },
    )
    assert legacy.status_code == 422, legacy.text
    assert "reasoning_effort" in legacy.text

    approve_path = f"/agent-lab/sessions/{session_id}/recommendations/proposals/proposal-1/approve"
    stale = await client.post(approve_path, json={"revision": listed_proposal["revision"]})
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"] == "This recommendation changed; reload and try again"
    approved = await client.post(approve_path, json={"revision": edited_proposal["revision"]})
    assert approved.status_code == 200, approved.text
    body = approved.json()
    [stored_proposal] = body["auto"]["proposals"]
    assert stored_proposal["status"] == "approved"
    assert stored_proposal["proposal"]["changes"] == [
        {"path": "reasoning", "operation": "set", "rationale": "More reasoning.", "value": effort_medium}
    ]
    assert stored_proposal["proposal"]["effective_config"]["runtime_overrides"]["reasoning"] == effort_medium
    assert "reasoning_effort" not in stored_proposal["proposal"]["effective_config"]["runtime_overrides"]
    new_candidate = next(c for c in body["candidates"] if c["id"] == stored_proposal["approved_candidate_id"])
    assert new_candidate["runtime_overrides"]["reasoning"]["effort"] == "medium"
    stored = await _session_metadata(session_id)
    stored_new = next(c for c in stored["candidates"] if c["id"] == new_candidate["id"])
    assert stored_new["runtime_overrides"]["reasoning"] == {"mode": "effort", "effort": "medium"}
    assert "reasoning_effort" not in stored_new["runtime_overrides"]
    assert principal.principal_kind == "human"
