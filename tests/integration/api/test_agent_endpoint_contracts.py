"""Agent endpoint contracts through real HTTP and PostgreSQL writes.

Covers the ``/agents`` wire shape, the new-agent template and how ``POST /agents`` applies it, the ``available``
switch (MainAgent always available; an unavailable agent is not chatted with, delegated to, or assignable), sub-agent
links as idempotent assignments, guardrail re-assignment on a created agent, deletion rules, and the ``ApiError`` body.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import os
from unittest.mock import AsyncMock
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text

from app.asgi import app
from app.endpoints.agents import AgentDetail, AgentSummary
from app.endpoints.shared import get_agent_by_id
from app.middleware.auth0_middleware import get_current_principal, get_current_user
from config.settings import MAIN_AGENT_NAME
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.agents.shared_registry import set_agent_registry
from framework.artifacts.defaults import artifact_id_for
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.database.connection import close_database, get_database, set_current_tenant
from framework.execution.scoped_runtime import executable_is_enabled_by_runtime_decisions
from framework.guardrails.constants import PII_GUARDRAIL_ID
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

pytestmark = [pytest.mark.integration, pytest.mark.database]

_TEMPLATE_FIELDS = {
    "resolved_llm_config",
    "tool_ids",
    "skill_ids",
    "artifact_type_ids",
    "knowledge_base_ids",
    "prompt_block_ids",
    "mention_type_ids",
    "parent_ids",
}


def _principal(subject: str):
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id(subject),
        email=f"{subject.split('|')[-1]}@example.com",
        tenant_name=os.environ["TENANT"],
        principal_type="user",
        token_scopes=[],
    )


# The development bypass principal is the tenant admin; any other user is not.
def _admin():
    return _principal("dev|local-dev-user")


def _member():
    return _principal("auth0|agents-member")


def _act_as(principal) -> None:
    app.dependency_overrides[get_current_user] = lambda: principal
    app.dependency_overrides[get_current_principal] = lambda: principal


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    set_current_tenant(os.environ["TENANT"])
    await close_database()
    set_agent_registry(DatabaseBackedRegistry(cache_enabled=False))
    created: list[str] = []
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http_client:
            http_client.created_agent_ids = created  # type: ignore[attr-defined]
            yield http_client
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_current_principal, None)
        if created:
            async with (await get_database()).async_session_factory() as session:
                await session.execute(text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": created})
                await session.commit()
        set_agent_registry(None)
        await close_database()
        set_current_tenant(None)


async def _main_agent_id(client: AsyncClient) -> str:
    response = await client.get("/api/v1/agents", params={"name": MAIN_AGENT_NAME})
    assert response.status_code == 200, response.text
    (main,) = response.json()
    return main["id"]


async def _create(client: AsyncClient, **body) -> dict:
    response = await client.post(
        "/api/v1/agents", json={"name": f"AgentContract{uuid4().hex}", "description": "Contract agent", **body}
    )
    assert response.status_code == 201, response.text
    client.created_agent_ids.append(response.json()["id"])  # type: ignore[attr-defined]
    return response.json()


async def test_agent_creation_distinguishes_catalog_conflict_from_storage_failure(client, monkeypatch):
    _act_as(_admin())
    agent = await _create(client)
    conflict = await client.post("/api/v1/agents", json={"name": agent["name"], "description": "Duplicate"})
    assert (conflict.status_code, conflict.json()["code"]) == (409, "agent_conflict")

    name = f"AgentContract{uuid4().hex}"
    monkeypatch.setattr("app.asgi.local_development_features_enabled", lambda: False)
    failure = "stored guardrail metadata is corrupt"
    database = await get_database()
    monkeypatch.setattr(type(database), "assign_guardrails_in_session", AsyncMock(side_effect=ValueError(failure)))
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as transport:
        response = await transport.post("/api/v1/agents", json={"name": name, "description": "Rollback"})
    assert response.status_code == 500
    assert failure not in response.text
    async with database.async_session_factory() as session:
        assert await session.scalar(text("SELECT count(*) FROM agents WHERE name=:name"), {"name": name}) == 0


async def test_list_and_detail_wire_shape(client: AsyncClient) -> None:
    _act_as(_admin())
    listing = await client.get("/api/v1/agents")
    assert listing.status_code == 200, listing.text
    main = next(row for row in listing.json() if row["name"] == MAIN_AGENT_NAME)
    assert set(main) == set(AgentSummary.model_fields)
    assert (main["source"], main["available"], main["editable"], main["role"]) == ("system", True, True, "agent")
    assert main["default_for_new_agent"] is False

    detail = await client.get(f"/api/v1/agents/{main['id']}")
    assert detail.status_code == 200, detail.text
    assert set(detail.json()) == set(AgentDetail.model_fields)
    assert {key: detail.json()[key] for key in main} == main

    _act_as(_member())
    member_detail = await client.get(f"/api/v1/agents/{main['id']}")
    assert member_detail.status_code == 200, member_detail.text
    assert member_detail.json()["editable"] is False
    denied = await client.patch(f"/api/v1/agents/{main['id']}", json={"description": "Member edit"})
    assert denied.status_code == 403, denied.text

    _act_as(_admin())
    missing = await client.get(f"/api/v1/agents/{uuid4()}")
    assert missing.status_code == 404
    assert missing.json()["code"] == "agent_not_found"


async def test_designer_admin_configuration_survives_bootstrap_and_deletion_is_refused(
    processing_tenant: str, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = "openai/gpt-5.4-mini"
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={model}, default_model=model))
    db = await get_database()
    await bootstrap_tenant(db)
    path = "/api/v1/agents/35e3fbd6-e145-46f2-b091-8db7e53b4ea2"

    _act_as(_member())
    listed = await client.get("/api/v1/agents", params={"name": "AgentflowDesigner"})
    assert listed.status_code == 200, listed.text
    (designer,) = listed.json()
    assert designer["id"] == path.rsplit("/", 1)[-1]
    assert (designer["display_name"], designer["role"], designer["can_be_chat_root"]) == (
        "Agentflow Designer",
        "agent",
        True,
    )
    assert (designer["editable"], designer["deletable"]) == (False, False)
    denied = await client.patch(path, json={"description": "Member edit"})
    assert (denied.status_code, denied.json()["code"]) == (403, "permission_denied")
    _act_as(
        authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|designer-identity-only"),
            tenant_name=processing_tenant,
            token_scopes=("agentflow:agent-identity:write",),
        )
    )
    denied = await client.patch(path, json={"display_name_override": "Member rename"})
    assert (denied.status_code, denied.json()["code"]) == (403, "permission_denied")

    _act_as(_admin())
    changed = await client.patch(
        path,
        json={"display_name_override": "Workflow Designer", "llm_config": {"model": model}},
    )
    assert changed.status_code == 200, changed.text
    assert (changed.json()["editable"], changed.json()["deletable"]) == (True, False)
    prompt_response = await client.get(f"{path}/prompt-blocks")
    assert prompt_response.status_code == 200, prompt_response.text
    prompt = prompt_response.json()
    edited_prompt = [block_id for block_id in prompt["prompt_block_ids"] if block_id != "agentflow_designer_role"]
    assert edited_prompt != prompt["prompt_block_ids"]
    saved = await client.put(
        f"{path}/prompt-blocks",
        json={
            "prompt_block_ids": edited_prompt,
            "expected_revision": prompt["revision"],
            "expected_catalog_revision": prompt["catalog_revision"],
        },
    )
    assert saved.status_code == 200, saved.text
    denied = await client.delete(path)
    assert (denied.status_code, denied.json()["code"]) == (409, "agent_system_readonly")

    await bootstrap_tenant(db)
    detail = await client.get(path)
    assert detail.status_code == 200, detail.text
    assert detail.json()["display_name"] == "Workflow Designer"
    assert detail.json()["llm_config"]["model"] == model
    prompt = await client.get(f"{path}/prompt-blocks")
    assert prompt.status_code == 200, prompt.text
    assert prompt.json()["prompt_block_ids"] == edited_prompt


@pytest.mark.parametrize("enabled", [set(), {"openai/gpt-5.4-mini"}])
async def test_catalog_output_limit_tracks_whether_a_model_can_run(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, enabled: set[str]
) -> None:
    """An unconfigured workspace remains browsable without inventing an output budget."""
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled=enabled))
    _act_as(_admin())
    listing = await client.get("/api/v1/agents")
    assert listing.status_code == 200, listing.text
    main = next(row for row in listing.json() if row["name"] == MAIN_AGENT_NAME)
    detail = await client.get(f"/api/v1/agents/{main['id']}")
    template = await client.get("/api/v1/agents/new-agent-template")
    for response in (detail, template):
        assert response.status_code == 200, response.text
    for config in (
        main["resolved_llm_config"],
        detail.json()["resolved_llm_config"],
        template.json()["resolved_llm_config"],
    ):
        if enabled:
            assert config["model"] == "openai/gpt-5.4-mini"
            assert isinstance(config["max_tokens"], int) and config["max_tokens"] > 0
        else:
            assert config["model"] is None
            assert config["max_tokens"] is None


async def test_new_agent_template_is_what_create_applies_to_omitted_lists(client: AsyncClient) -> None:
    _act_as(_member())
    denied = await client.get("/api/v1/agents/new-agent-template")
    assert denied.status_code == 403
    assert denied.json()["code"] == "permission_denied"
    denied_create = await client.post("/api/v1/agents", json={"name": "Denied", "description": "No"})
    assert denied_create.status_code == 403

    _act_as(_admin())
    main_id = await _main_agent_id(client)
    template = await client.get("/api/v1/agents/new-agent-template")
    assert template.status_code == 200, template.text
    template = template.json()
    assert set(template) == _TEMPLATE_FIELDS
    assert template["parent_ids"] == [main_id]
    assert template["knowledge_base_ids"] == []
    # Core alone registers no extension artifact types, so the template keeps its core types in template order.
    assert template["artifact_type_ids"] == [artifact_id_for(name) for name in ("html_canvas", "report", "spreadsheet")]

    created = await _create(client)
    assert [parent["id"] for parent in created["agents"]] == [main_id]
    assert (created["source"], created["available"], created["editable"], created["role"]) == (
        "custom",
        True,
        True,
        "sub_agent",
    )
    skills = await client.get(f"/api/v1/agents/{created['id']}/skills")
    assert {skill["id"] for skill in skills.json()} == set(template["skill_ids"])
    artifact_types = await client.get(f"/api/v1/agents/{created['id']}/artifact-types")
    assert {artifact["id"] for artifact in artifact_types.json()} == set(template["artifact_type_ids"])
    guardrails = await client.get(f"/api/v1/agents/{created['id']}/guardrails")
    # A new agent holds no guardrail unless its create request lists one.
    assert guardrails.json() == []
    sub_agents = await client.get(f"/api/v1/agents/{main_id}/sub-agents")
    assert created["id"] in {row["id"] for row in sub_agents.json()}

    catalog = await client.get("/api/v1/skills")
    assert {skill["id"] for skill in catalog.json() if skill["default_for_new_agent"] and skill["available"]} == set(
        template["skill_ids"]
    )
    artifact_catalog = await client.get("/api/v1/artifact-types")
    assert {row["id"] for row in artifact_catalog.json() if row["default_for_new_agent"]} == set(
        template["artifact_type_ids"]
    )


async def test_create_uses_explicit_lists_exactly(client: AsyncClient) -> None:
    _act_as(_admin())
    created = await _create(client, **dict.fromkeys(_TEMPLATE_FIELDS - {"prompt_block_ids", "resolved_llm_config"}, []))
    assert created["agents"] == []
    for segment in ("skills", "artifact-types", "knowledge-bases", "guardrails"):
        assigned = await client.get(f"/api/v1/agents/{created['id']}/{segment}")
        assert assigned.status_code == 200, assigned.text
        assert assigned.json() == [], segment

    retired = await client.post(
        "/api/v1/agents", json={"name": f"Retired{uuid4().hex}", "description": "Retired fields", "kb_ids": []}
    )
    assert retired.status_code == 422


async def test_availability_gates_listing_chat_delegation_and_assignment(client: AsyncClient) -> None:
    _act_as(_admin())
    main_id = await _main_agent_id(client)
    agent = await _create(client)

    paused = await client.patch(f"/api/v1/agents/{agent['id']}", json={"available": False})
    assert paused.status_code == 200, paused.text
    assert paused.json()["available"] is False
    listed = await client.get("/api/v1/agents")
    assert agent["id"] not in {row["id"] for row in listed.json()}
    listed = await client.get("/api/v1/agents", params={"include_unavailable": True})
    assert agent["id"] in {row["id"] for row in listed.json()}
    assigned = await client.get(f"/api/v1/agents/{main_id}/sub-agents")
    assert agent["id"] not in {row["id"] for row in assigned.json()}

    runtime_agent = await get_agent_by_id(agent["id"])
    assert executable_is_enabled_by_runtime_decisions(
        {}, executable=runtime_agent, resource_name=runtime_agent.name
    ) is (False)
    chat = await client.post(
        f"/api/v1/agents/{agent['id']}/chat", json={"message": "hello", "message_id": str(uuid4()), "stream": False}
    )
    assert chat.status_code == 409, chat.text

    other = await _create(client, parent_ids=[])
    unassignable = await client.put(f"/api/v1/agents/{other['id']}/sub-agents/{agent['id']}")
    assert unassignable.status_code == 409
    assert unassignable.json()["code"] == "agent_unavailable"

    _act_as(_member())
    member_listing = await client.get("/api/v1/agents", params={"include_unavailable": True})
    assert member_listing.status_code == 403

    _act_as(_admin())
    resumed = await client.patch(f"/api/v1/agents/{agent['id']}", json={"available": True})
    assert resumed.json()["available"] is True
    assert executable_is_enabled_by_runtime_decisions(
        {}, executable=await get_agent_by_id(agent["id"]), resource_name=agent["name"]
    )


async def test_main_agent_is_always_available_and_code_defined_fields_are_read_only(client: AsyncClient) -> None:
    _act_as(_admin())
    main_id = await _main_agent_id(client)
    unavailable = await client.patch(f"/api/v1/agents/{main_id}", json={"available": False})
    assert unavailable.status_code == 409
    assert unavailable.json()["code"] == "agent_always_available"
    renamed = await client.patch(f"/api/v1/agents/{main_id}", json={"name": "Renamed"})
    assert renamed.status_code == 409
    assert renamed.json()["code"] == "agent_system_readonly"
    nulled = await client.patch(f"/api/v1/agents/{main_id}", json={"description": None})
    assert nulled.status_code == 422
    assignment_list = await client.patch(f"/api/v1/agents/{main_id}", json={"tool_ids": []})
    assert assignment_list.status_code == 422
    main = await client.get(f"/api/v1/agents/{main_id}")
    assert main.json()["available"] is True
    async with (await get_database()).async_session_factory() as session:
        with pytest.raises(Exception, match="ck_agents_main_agent_available"):
            await session.execute(text("UPDATE agents SET available = false WHERE id = :id"), {"id": main_id})


async def test_sub_agent_links_are_idempotent_assignments(client: AsyncClient) -> None:
    _act_as(_admin())
    main_id = await _main_agent_id(client)
    parent = await _create(client, parent_ids=[])
    child = await _create(client, parent_ids=[])

    for _ in range(2):
        assigned = await client.put(f"/api/v1/agents/{parent['id']}/sub-agents/{child['id']}")
        assert assigned.status_code == 200, assigned.text
        assert [ref["id"] for ref in assigned.json()["agents"]] == [parent["id"]]
    listed = await client.get(f"/api/v1/agents/{parent['id']}/sub-agents")
    assert [row["id"] for row in listed.json()] == [child["id"]]

    cycle = await client.put(f"/api/v1/agents/{child['id']}/sub-agents/{parent['id']}")
    assert cycle.status_code == 409
    assert cycle.json()["code"] == "agent_cycle"
    main_as_child = await client.put(f"/api/v1/agents/{parent['id']}/sub-agents/{main_id}")
    assert main_as_child.status_code == 409
    assert main_as_child.json()["code"] == "agent_not_assignable"

    _act_as(_member())
    denied = await client.delete(f"/api/v1/agents/{parent['id']}/sub-agents/{child['id']}")
    assert denied.status_code == 403

    _act_as(_admin())
    for _ in range(2):
        removed = await client.delete(f"/api/v1/agents/{parent['id']}/sub-agents/{child['id']}")
        assert removed.status_code == 204, removed.text
    listed = await client.get(f"/api/v1/agents/{parent['id']}/sub-agents")
    assert listed.json() == []


async def test_delete_rules(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _act_as(_admin())
    main_id = await _main_agent_id(client)
    agent = await _create(client)

    # The original author's current tenant role controls deletion after demotion.
    with monkeypatch.context() as demoted:
        demoted.setattr("app.endpoints.agents._is_admin", AsyncMock(return_value=False))
        denied_creator = await client.delete(f"/api/v1/agents/{agent['id']}")
        assert denied_creator.status_code == 403, denied_creator.text
        assert denied_creator.json()["code"] == "permission_denied"

    _act_as(_member())
    denied = await client.delete(f"/api/v1/agents/{agent['id']}")
    assert denied.status_code == 403
    assert denied.json()["code"] == "permission_denied"

    _act_as(_admin())
    system = await client.delete(f"/api/v1/agents/{main_id}")
    assert system.status_code == 409
    assert system.json()["code"] == "agent_system_readonly"
    deleted = await client.delete(f"/api/v1/agents/{agent['id']}")
    assert deleted.status_code == 204, deleted.text
    gone = await client.get(f"/api/v1/agents/{agent['id']}")
    assert gone.status_code == 404
    sub_agents = await client.get(f"/api/v1/agents/{main_id}/sub-agents")
    assert agent["id"] not in {row["id"] for row in sub_agents.json()}


async def test_assigning_a_guardrail_again_takes_the_current_tenant_settings(client: AsyncClient) -> None:
    _act_as(_admin())
    setting_path = f"/api/v1/guardrails/{PII_GUARDRAIL_ID}"
    editable = ("replacement_message", "cadence", "check_every_n_messages", "on_violation")
    before = (await client.get(setting_path)).json()
    agent = await _create(client)
    assignment_path = f"/api/v1/agents/{agent['id']}/guardrails/{PII_GUARDRAIL_ID}"
    try:
        for edit in (
            {"replacement_message": "Remove the sensitive data.", "check_every_n_messages": 2},
            {"replacement_message": "Remove every credential.", "check_every_n_messages": 4},
        ):
            edited = await client.patch(setting_path, json=edit)
            assert edited.status_code == 200, edited.text
            current = {key: edited.json()[key] for key in editable}

            assigned = await client.put(assignment_path)
            assert assigned.status_code == 200, assigned.text
            assert {key: assigned.json()["assignment"][key] for key in editable} == current

            removed = await client.delete(assignment_path)
            assert removed.status_code == 204, removed.text
    finally:
        restored = await client.patch(setting_path, json={key: before[key] for key in editable})
        assert restored.status_code == 200, restored.text
