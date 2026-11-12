"""The legacy ``reasoning_effort`` input is converted to ``ReasoningConfig`` at every boundary, on real PostgreSQL.

Agent create and patch, the system-agent reasoning patch, Agent Lab candidate overrides and recommendation
approval, and agent chat run through their production routes. Stored agent configs and Agent Lab candidates
hold only ``reasoning``; stored recommendation proposals keep the effort change path that the pinned SDK parses.
Each request that carries the legacy field logs one ``legacy_reasoning_effort`` warning.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
import json
import logging
from typing import Any
import uuid

from aiohttp import web
from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa

from app.endpoints import agent_lab, agents, execution as execution_endpoint, shared as shared_endpoint
from app.endpoints.principal_guards import MACHINE_TENANT_ADMIN_SCOPE
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.database.connection import get_async_session, get_database
from framework.database.migration_models import Agent
from framework.services.conversation_service import ConversationService
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.tools import background_children as harness_module
from tests.integration.tools.background_children import MODEL, ProviderCall, background_children

pytestmark = [pytest.mark.integration, pytest.mark.database]

EFFORT_HIGH = {"mode": "effort", "effort": "high"}


@contextmanager
def legacy_reasoning_logs() -> Iterator[list[logging.LogRecord]]:
    records: list[logging.LogRecord] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if getattr(record, "event", None) == "legacy_reasoning_effort":
                records.append(record)

    handler = Collect(level=logging.WARNING)
    framework_logger = logging.getLogger("agent_framework")
    framework_logger.addHandler(handler)
    try:
        yield records
    finally:
        framework_logger.removeHandler(handler)


def _app(principal: Any) -> FastAPI:
    app = FastAPI()
    app.include_router(agents.router, prefix="/api/v1")
    app.include_router(agent_lab.router, prefix="/api/v1")
    app.include_router(execution_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[agents.get_current_user] = lambda: principal
    app.dependency_overrides[agent_lab.get_current_principal] = lambda: principal
    app.dependency_overrides[execution_endpoint.get_current_principal] = lambda: principal
    return app


async def _stored_llm_config(agent_id: str) -> dict[str, Any]:
    async with get_async_session() as session:
        return (
            await session.execute(sa.text("SELECT llm_config FROM agents WHERE id = :id"), {"id": agent_id})
        ).scalar_one()


async def _write_stored_llm_config(agent_id: str, llm_config: dict[str, Any]) -> None:
    """Write a config the way a release before the boundary conversion stored it."""
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text("UPDATE agents SET llm_config = CAST(:config AS json) WHERE id = :id"),
            {"config": json.dumps(llm_config), "id": agent_id},
        )


def _current_agent_registry() -> Any:
    try:
        return shared_endpoint.get_agent_registry()
    except RuntimeError:
        return None


@pytest_asyncio.fixture
async def admin_client(bootstrapped_tenant: str, monkeypatch) -> AsyncIterator[tuple[httpx.AsyncClient, Any]]:
    db = await get_database()
    assert (await bootstrap_tenant(db)).errors == []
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


async def test_agent_writes_store_only_reasoning_and_log_each_legacy_request(admin_client):
    client, _principal = admin_client

    with legacy_reasoning_logs() as logs:
        legacy = await _create_agent(client, {"model": "openai/gpt-5.4", "reasoning_effort": "high"})
        canonical = await _create_agent(client, {"model": "openai/gpt-5.4", "reasoning": EFFORT_HIGH})

    expected = {"model": "openai/gpt-5.4", "reasoning": EFFORT_HIGH}
    assert await _stored_llm_config(legacy["id"]) == expected
    assert await _stored_llm_config(canonical["id"]) == expected
    assert legacy["llm_config"] == canonical["llm_config"] == expected
    [created_log] = logs
    assert created_log.data == {
        "entry_point": "POST /agents",
        "principal_kind": "human",
        "fields": ["llm_config.reasoning_effort"],
    }

    with legacy_reasoning_logs() as logs:
        disabled = await client.patch(f"/agents/{canonical['id']}", json={"llm_config": {"reasoning_effort": "none"}})
        assert disabled.status_code == 200, disabled.text
        both = await client.patch(
            f"/agents/{canonical['id']}",
            json={"llm_config": {"reasoning_effort": "low", "reasoning": EFFORT_HIGH}},
        )
    assert both.status_code == 422, both.text
    assert await _stored_llm_config(canonical["id"]) == {"model": "openai/gpt-5.4", "reasoning": {"mode": "disabled"}}
    assert [record.data["entry_point"] for record in logs] == ["PATCH /agents/{agent_id}"]

    # A config stored with the legacy key becomes canonical on its next write, keeping the saved effort.
    await _write_stored_llm_config(legacy["id"], {"model": "openai/gpt-5.4", "reasoning_effort": "medium"})
    with legacy_reasoning_logs() as logs:
        patched = await client.patch(f"/agents/{legacy['id']}", json={"llm_config": {"temperature": 0.4}})
    assert patched.status_code == 200, patched.text
    assert await _stored_llm_config(legacy["id"]) == {
        "model": "openai/gpt-5.4",
        "temperature": 0.4,
        "reasoning": {"mode": "effort", "effort": "medium"},
    }
    assert logs == []


async def test_system_agent_reasoning_patch_stores_only_reasoning(admin_client):
    client, _principal = admin_client
    db = await get_database()
    main = next(agent for agent in await db.list_agents(limit=None) if agent.name == "MainAgent")
    original = await _stored_llm_config(main.id)
    try:
        with legacy_reasoning_logs() as logs:
            response = await client.patch(f"/agents/{main.id}", json={"llm_config": {"reasoning_effort": "medium"}})
        assert response.status_code == 200, response.text
        stored = await _stored_llm_config(main.id)
        assert "reasoning_effort" not in stored
        assert stored["reasoning"] == {"mode": "effort", "effort": "medium"}
        assert [record.data["entry_point"] for record in logs] == ["PATCH /agents/{agent_id}"]
    finally:
        await _write_stored_llm_config(main.id, original)


async def _lab_agent(llm_config: dict[str, Any]) -> str:
    """A top-level agent whose config was stored, with the legacy key, before the boundary conversion."""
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


async def test_agent_lab_candidates_store_reasoning_and_legacy_proposals_apply(admin_client):
    client, principal = admin_client
    agent_id = await _lab_agent({"model": "openai/gpt-5.4", "reasoning_effort": "high"})

    created = await client.post("/agent-lab/sessions", json={"candidate_ids": [agent_id]})
    assert created.status_code == 201, created.text
    session = created.json()
    session_id = session["id"]
    [candidate] = session["candidates"]
    assert candidate["runtime_defaults"]["reasoning"]["mode"] == "effort"
    assert candidate["runtime_defaults"]["reasoning"]["effort"] == "high"
    assert candidate["runtime_defaults"]["reasoning_effort"] is None
    [stored_candidate] = (await _session_metadata(session_id))["candidates"]
    assert stored_candidate["runtime_defaults"]["reasoning"] == EFFORT_HIGH
    assert "reasoning_effort" not in stored_candidate["runtime_defaults"]

    # A recommendation stored in the effort form the analyst emits and the pinned SDK parses.
    proposal = {
        "id": "proposal-1",
        "title": "Think harder",
        "hypothesis": "The answer skipped a decomposition step.",
        "changes": [
            {"path": "reasoning_effort", "operation": "set", "rationale": "More reasoning.", "value": "medium"}
        ],
        "effective_config": {"runtime_overrides": {"reasoning_effort": "medium"}},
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
    await ConversationService.add_system_event_part(
        conversation_id=session_id,
        content="Explain the plan.",
        part_id=message_id,
        extra_metadata={"agent_lab_event": "message", "message_id": message_id, "responses": []},
    )

    listed = await client.get(f"/agent-lab/sessions/{session_id}")
    assert listed.status_code == 200, listed.text
    assert listed.json()["auto"]["proposals"][0]["proposal"]["changes"][0]["path"] == "reasoning_effort"

    approved = await client.post(f"/agent-lab/sessions/{session_id}/recommendations/proposals/proposal-1/approve")
    assert approved.status_code == 200, approved.text
    body = approved.json()
    [stored_proposal] = body["auto"]["proposals"]
    assert stored_proposal["status"] == "approved"
    assert stored_proposal["proposal"]["changes"] == [
        {"path": "reasoning_effort", "operation": "set", "rationale": "More reasoning.", "value": "medium"}
    ]
    assert stored_proposal["proposal"]["effective_config"]["runtime_overrides"]["reasoning_effort"] == "medium"
    assert "reasoning" not in stored_proposal["proposal"]["effective_config"]["runtime_overrides"]
    new_candidate = next(c for c in body["candidates"] if c["id"] == stored_proposal["approved_candidate_id"])
    assert new_candidate["runtime_overrides"]["reasoning"]["effort"] == "medium"
    assert new_candidate["runtime_overrides"]["reasoning_effort"] is None
    stored = await _session_metadata(session_id)
    stored_new = next(c for c in stored["candidates"] if c["id"] == new_candidate["id"])
    assert stored_new["runtime_overrides"]["reasoning"] == {"mode": "effort", "effort": "medium"}
    assert "reasoning_effort" not in stored_new["runtime_overrides"]
    assert principal.principal_kind == "human"


# ---------------------------------------------------------------------------
# Chat: the legacy field and its ReasoningConfig equivalent send the same provider request.
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def children(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[..., Any]]:
    async with background_children(monkeypatch) as start:
        yield start


async def test_chat_legacy_reasoning_effort_sends_the_same_provider_request(children, monkeypatch):
    bodies: list[dict[str, Any]] = []
    handle = harness_module.ScriptedAnthropic.handle

    async def recording_handle(self, request: web.Request) -> web.StreamResponse:
        bodies.append(await request.json())
        return await handle(self, request)

    monkeypatch.setattr(harness_module.ScriptedAnthropic, "handle", recording_handle)

    def script(call: ProviderCall) -> list[str]:
        return ["Done." if call.agent == "MainAgent" and call.tool_names else "Title"]

    harness = await children(script)
    previous = _current_agent_registry()
    shared_endpoint.set_agent_registry(DatabaseBackedRegistry())
    principal = authenticated_principal_fixture(user_id=harness.user_id, tenant_name=harness.tenant)
    agent_id = harness.agent_ids["MainAgent"]

    async def turn(client: httpx.AsyncClient, reasoning_fields: dict[str, Any]) -> dict[str, Any]:
        conversation = await ConversationService.create_conversation(
            owner_user_id=harness.user_id, title="Reasoning boundary", agent_id=agent_id
        )
        start = len(bodies)
        response = await client.post(
            f"/agents/{agent_id}/chat",
            json={
                "message": "Say done.",
                "conversation_id": conversation.id,
                "message_id": f"up_{uuid.uuid4().hex[:12]}",
                "stream": False,
                "model": MODEL,
                **reasoning_fields,
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["run_status"] == "completed", response.text
        [main_turn] = [body for body in bodies[start:] if body.get("tools")]
        return main_turn

    try:
        transport = httpx.ASGITransport(app=_app(principal))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver/api/v1") as client:
            with legacy_reasoning_logs() as logs:
                legacy = await turn(client, {"reasoning_effort": "high"})
                canonical = await turn(client, {"reasoning": EFFORT_HIGH})
    finally:
        shared_endpoint.set_agent_registry(previous)

    sent_controls = ("thinking", "output_config", "max_tokens", "temperature", "model")
    assert {key: legacy.get(key) for key in sent_controls} == {key: canonical.get(key) for key in sent_controls}
    assert legacy["thinking"]["type"] == "enabled"
    [chat_log] = logs
    assert chat_log.data == {
        "entry_point": "POST /agents/{agent_id}/chat",
        "principal_kind": "human",
        "fields": ["reasoning_effort"],
    }
