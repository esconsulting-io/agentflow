"""Agent endpoint contracts through real HTTP and PostgreSQL writes.

Covers the ``/agents`` wire shape, the new-agent template and how ``POST /agents`` applies it, the ``available``
switch (MainAgent always available; an unavailable agent is not chatted with, delegated to, or assignable), sub-agent
links as idempotent assignments, guardrail re-assignment on a created agent, deletion rules, and the ``ApiError`` body.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
import os
from unittest.mock import AsyncMock
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text

from agentflow_core.agent_catalog.shared_registry import set_agent_registry
from agentflow_core.agents.configuration_service import AgentConfigurationService
from agentflow_core.app.asgi import app
from agentflow_core.app.endpoints.agents import AgentDetail, AgentSummary
from agentflow_core.app.endpoints.shared import get_agent_by_id
from agentflow_core.artifacts.defaults import artifact_id_for
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.catalog.guardrail_assignments import GuardrailAssignmentStore
from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.database.connection import close_database, get_database, set_current_tenant
from agentflow_core.database.migration_models import ScopedResourceBindingModel
from agentflow_core.execution.scoped_runtime import executable_is_enabled_by_runtime_decisions
from agentflow_core.guardrails.constants import PII_GUARDRAIL_ID
from agentflow_core.scoping.resource_binding_writes import upsert_scoped_resource_binding_in_session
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


def _principal(subject: str, *, scopes: tuple[str, ...] = ()):
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id(subject),
        email=f"{subject.split('|')[-1]}@example.com",
        tenant_name=os.environ["TENANT"],
        principal_type="user",
        token_scopes=list(scopes),
    )


# A tenant admin holds the signed admin scope; any other user is not an admin.
def _admin():
    return _principal("auth0|tenant-admin", scopes=("agentflow:admin",))


def _member():
    return _principal("auth0|agents-member")


@pytest.fixture
async def agent_contract_client(managed_catalog: Callable[[], None]) -> AsyncIterator[AsyncClient]:
    # The shared tenant is already synced. Bootstrapping it again under a test's model policy would save that
    # policy's models as the tenant's guardrail defaults, for every later test on this worker.
    managed_catalog()
    set_current_tenant(os.environ["TENANT"])
    await close_database()
    set_agent_registry(DatabaseBackedRegistry(cache_enabled=False))
    created: list[str] = []
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http_client:
            http_client.created_agent_ids = created  # type: ignore[attr-defined]
            yield http_client
    finally:
        for agent_id in created:
            await AgentConfigurationService.delete_agent(agent_id)  # also corrects the parent's sub-agent count
        set_agent_registry(None)
        await close_database()
        set_current_tenant(None)


async def _main_agent_id(agent_contract_client: AsyncClient) -> str:
    response = await agent_contract_client.get("/api/v1/agents", params={"name": MAIN_AGENT_NAME})
    assert response.status_code == 200, response.text
    (main,) = response.json()
    return main["id"]


async def _create(agent_contract_client: AsyncClient, **body) -> dict:
    response = await agent_contract_client.post(
        "/api/v1/agents", json={"name": f"AgentContract{uuid4().hex}", "description": "Contract agent", **body}
    )
    assert response.status_code == 201, response.text
    agent_contract_client.created_agent_ids.append(response.json()["id"])  # type: ignore[attr-defined]
    return response.json()


async def test_agent_creation_distinguishes_catalog_conflict_from_storage_failure(
    act_as, agent_contract_client, monkeypatch
):
    act_as(_admin())
    agent = await _create(agent_contract_client)
    conflict = await agent_contract_client.post(
        "/api/v1/agents", json={"name": agent["name"], "description": "Duplicate"}
    )
    assert (conflict.status_code, conflict.json()["code"]) == (409, "agent_conflict")

    name = f"AgentContract{uuid4().hex}"
    monkeypatch.setattr("agentflow_core.app.asgi.local_development_features_enabled", lambda: False)
    failure = "stored guardrail metadata is corrupt"
    database = await get_database()
    monkeypatch.setattr(
        GuardrailAssignmentStore, "assign_guardrails_in_session", AsyncMock(side_effect=ValueError(failure))
    )
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as transport:
        response = await transport.post("/api/v1/agents", json={"name": name, "description": "Rollback"})
    assert response.status_code == 500
    assert failure not in response.text
    async with database.async_session_factory() as session:
        assert await session.scalar(text("SELECT count(*) FROM agents WHERE name=:name"), {"name": name}) == 0


async def test_list_and_detail_wire_shape(act_as, agent_contract_client: AsyncClient) -> None:
    act_as(_admin())
    listing = await agent_contract_client.get("/api/v1/agents")
    assert listing.status_code == 200, listing.text
    main = next(row for row in listing.json() if row["name"] == MAIN_AGENT_NAME)
    assert set(main) == set(AgentSummary.model_fields)
    assert (main["source"], main["available"], main["editable"], main["role"]) == ("system", True, True, "agent")
    assert main["default_for_new_agent"] is False

    detail = await agent_contract_client.get(f"/api/v1/agents/{main['id']}")
    assert detail.status_code == 200, detail.text
    assert set(detail.json()) == set(AgentDetail.model_fields)
    assert {key: detail.json()[key] for key in main} == main

    act_as(_member())
    member_detail = await agent_contract_client.get(f"/api/v1/agents/{main['id']}")
    assert member_detail.status_code == 200, member_detail.text
    assert member_detail.json()["editable"] is False
    denied = await agent_contract_client.patch(f"/api/v1/agents/{main['id']}", json={"description": "Member edit"})
    assert denied.status_code == 403, denied.text

    act_as(_admin())
    missing = await agent_contract_client.get(f"/api/v1/agents/{uuid4()}")
    assert missing.status_code == 404
    assert missing.json()["code"] == "agent_not_found"


@pytest.mark.parametrize("enabled", [set(), {"openai/gpt-5.4-mini"}])
async def test_catalog_output_limit_tracks_whether_a_model_can_run(
    act_as, agent_contract_client: AsyncClient, monkeypatch: pytest.MonkeyPatch, enabled: set[str]
) -> None:
    """An unconfigured workspace remains browsable without inventing an output budget."""
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled=enabled))
    act_as(_admin())
    listing = await agent_contract_client.get("/api/v1/agents")
    assert listing.status_code == 200, listing.text
    main = next(row for row in listing.json() if row["name"] == MAIN_AGENT_NAME)
    detail = await agent_contract_client.get(f"/api/v1/agents/{main['id']}")
    template = await agent_contract_client.get("/api/v1/agents/new-agent-template")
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


async def test_new_agent_template_is_what_create_applies_to_omitted_lists(
    act_as, agent_contract_client: AsyncClient
) -> None:
    act_as(_admin())
    main_id = await _main_agent_id(agent_contract_client)

    # A member's template has no parents: they may not change the template parents an admin's template names.
    act_as(_member())
    member_template = await agent_contract_client.get("/api/v1/agents/new-agent-template")
    assert member_template.status_code == 200, member_template.text
    assert member_template.json()["parent_ids"] == []
    denied_parent = await agent_contract_client.post(
        "/api/v1/agents", json={"name": f"AgentContract{uuid4().hex}", "description": "No", "parent_ids": [main_id]}
    )
    assert (denied_parent.status_code, denied_parent.json()["message"]) == (
        403,
        "Only the agent's creator or a tenant admin can change this agent.",
    )

    act_as(_admin())
    template = await agent_contract_client.get("/api/v1/agents/new-agent-template")
    assert template.status_code == 200, template.text
    template = template.json()
    assert set(template) == _TEMPLATE_FIELDS
    assert template["parent_ids"] == [main_id]
    assert template["knowledge_base_ids"] == []
    # Core alone registers no extension artifact types, so the template keeps its core types in template order.
    assert template["artifact_type_ids"] == [
        artifact_id_for(name) for name in ("chart", "table", "report", "spreadsheet")
    ]

    created = await _create(agent_contract_client)
    assert [parent["id"] for parent in created["agents"]] == [main_id]
    assert (created["source"], created["available"], created["editable"], created["role"]) == (
        "custom",
        True,
        True,
        "sub_agent",
    )
    skills = await agent_contract_client.get(f"/api/v1/agents/{created['id']}/skills")
    assert {skill["id"] for skill in skills.json()} == set(template["skill_ids"])
    artifact_types = await agent_contract_client.get(f"/api/v1/agents/{created['id']}/artifact-types")
    assert {artifact["id"] for artifact in artifact_types.json()} == set(template["artifact_type_ids"])
    guardrails = await agent_contract_client.get(f"/api/v1/agents/{created['id']}/guardrails")
    # A new agent holds no guardrail unless its create request lists one.
    assert guardrails.json() == []
    sub_agents = await agent_contract_client.get(f"/api/v1/agents/{main_id}/sub-agents")
    assert created["id"] in {row["id"] for row in sub_agents.json()}

    catalog = await agent_contract_client.get("/api/v1/skills")
    assert {skill["id"] for skill in catalog.json() if skill["default_for_new_agent"] and skill["available"]} == set(
        template["skill_ids"]
    )
    artifact_catalog = await agent_contract_client.get("/api/v1/artifact-types")
    assert {row["id"] for row in artifact_catalog.json() if row["default_for_new_agent"]} == set(
        template["artifact_type_ids"]
    )


async def test_create_uses_explicit_lists_exactly(act_as, agent_contract_client: AsyncClient) -> None:
    act_as(_admin())
    created = await _create(
        agent_contract_client, **dict.fromkeys(_TEMPLATE_FIELDS - {"prompt_block_ids", "resolved_llm_config"}, [])
    )
    assert created["agents"] == []
    for segment in ("skills", "artifact-types", "knowledge-bases", "guardrails"):
        assigned = await agent_contract_client.get(f"/api/v1/agents/{created['id']}/{segment}")
        assert assigned.status_code == 200, assigned.text
        assert assigned.json() == [], segment

    retired = await agent_contract_client.post(
        "/api/v1/agents", json={"name": f"Retired{uuid4().hex}", "description": "Retired fields", "kb_ids": []}
    )
    assert retired.status_code == 422


async def test_availability_gates_listing_chat_delegation_and_assignment(
    act_as, agent_contract_client: AsyncClient
) -> None:
    act_as(_admin())
    main_id = await _main_agent_id(agent_contract_client)
    agent = await _create(agent_contract_client)

    paused = await agent_contract_client.patch(f"/api/v1/agents/{agent['id']}", json={"available": False})
    assert paused.status_code == 200, paused.text
    assert paused.json()["available"] is False
    listed = await agent_contract_client.get("/api/v1/agents")
    assert agent["id"] not in {row["id"] for row in listed.json()}
    listed = await agent_contract_client.get("/api/v1/agents", params={"include_unavailable": True})
    assert agent["id"] in {row["id"] for row in listed.json()}
    assigned = await agent_contract_client.get(f"/api/v1/agents/{main_id}/sub-agents")
    assert agent["id"] not in {row["id"] for row in assigned.json()}

    runtime_agent = await get_agent_by_id(agent["id"])
    assert executable_is_enabled_by_runtime_decisions(
        {}, executable=runtime_agent, resource_name=runtime_agent.name
    ) is (False)
    chat = await agent_contract_client.post(
        f"/api/v1/agents/{agent['id']}/chat", json={"message": "hello", "message_id": str(uuid4()), "stream": False}
    )
    assert chat.status_code == 409, chat.text

    other = await _create(agent_contract_client, parent_ids=[])
    unassignable = await agent_contract_client.put(f"/api/v1/agents/{other['id']}/sub-agents/{agent['id']}")
    assert unassignable.status_code == 409
    assert unassignable.json()["code"] == "agent_unavailable"

    act_as(_member())
    member_listing = await agent_contract_client.get("/api/v1/agents", params={"include_unavailable": True})
    assert member_listing.status_code == 403

    act_as(_admin())
    resumed = await agent_contract_client.patch(f"/api/v1/agents/{agent['id']}", json={"available": True})
    assert resumed.json()["available"] is True
    assert executable_is_enabled_by_runtime_decisions(
        {}, executable=await get_agent_by_id(agent["id"]), resource_name=agent["name"]
    )


async def test_main_agent_is_always_available_and_code_defined_fields_are_read_only(
    act_as, agent_contract_client: AsyncClient
) -> None:
    act_as(_admin())
    main_id = await _main_agent_id(agent_contract_client)
    unavailable = await agent_contract_client.patch(f"/api/v1/agents/{main_id}", json={"available": False})
    assert unavailable.status_code == 409
    assert unavailable.json()["code"] == "agent_always_available"
    renamed = await agent_contract_client.patch(f"/api/v1/agents/{main_id}", json={"name": "Renamed"})
    assert renamed.status_code == 409
    assert renamed.json()["code"] == "agent_system_readonly"
    nulled = await agent_contract_client.patch(f"/api/v1/agents/{main_id}", json={"description": None})
    assert nulled.status_code == 422
    assignment_list = await agent_contract_client.patch(f"/api/v1/agents/{main_id}", json={"tool_ids": []})
    assert assignment_list.status_code == 422
    main = await agent_contract_client.get(f"/api/v1/agents/{main_id}")
    assert main.json()["available"] is True
    async with (await get_database()).async_session_factory() as session:
        with pytest.raises(Exception, match="ck_agents_main_agent_available"):
            await session.execute(text("UPDATE agents SET available = false WHERE id = :id"), {"id": main_id})


async def test_sub_agent_links_are_idempotent_assignments(act_as, agent_contract_client: AsyncClient) -> None:
    act_as(_admin())
    main_id = await _main_agent_id(agent_contract_client)
    parent = await _create(agent_contract_client, parent_ids=[])
    child = await _create(agent_contract_client, parent_ids=[])

    for _ in range(2):
        assigned = await agent_contract_client.put(f"/api/v1/agents/{parent['id']}/sub-agents/{child['id']}")
        assert assigned.status_code == 200, assigned.text
        assert [ref["id"] for ref in assigned.json()["agents"]] == [parent["id"]]
    listed = await agent_contract_client.get(f"/api/v1/agents/{parent['id']}/sub-agents")
    assert [row["id"] for row in listed.json()] == [child["id"]]

    cycle = await agent_contract_client.put(f"/api/v1/agents/{child['id']}/sub-agents/{parent['id']}")
    assert cycle.status_code == 409
    assert cycle.json()["code"] == "agent_cycle"
    main_as_child = await agent_contract_client.put(f"/api/v1/agents/{parent['id']}/sub-agents/{main_id}")
    assert main_as_child.status_code == 409
    assert main_as_child.json()["code"] == "agent_not_assignable"

    act_as(_member())
    denied = await agent_contract_client.delete(f"/api/v1/agents/{parent['id']}/sub-agents/{child['id']}")
    assert denied.status_code == 403

    act_as(_admin())
    for _ in range(2):
        removed = await agent_contract_client.delete(f"/api/v1/agents/{parent['id']}/sub-agents/{child['id']}")
        assert removed.status_code == 204, removed.text
    listed = await agent_contract_client.get(f"/api/v1/agents/{parent['id']}/sub-agents")
    assert listed.json() == []


async def test_deleting_agent_removes_only_its_bindings_across_scopes(
    act_as, agent_contract_client: AsyncClient
) -> None:
    act_as(_admin())
    agent_id = (await _create(agent_contract_client))["id"]
    other_id = (await _create(agent_contract_client))["id"]
    db = await get_database()
    provider = f"contract-{uuid4().hex}"

    async def remaining():
        async with db.async_session_factory() as session:
            rows = await session.execute(
                text("SELECT resource_type, resource_id, scope_id FROM scoped_resource_bindings WHERE provider = :p"),
                {"p": provider},
            )
            return set(rows.all())

    keep = {("sub_agent", other_id, "team"), ("tool", agent_id, "team")}
    remove = {("agent", agent_id, "team"), ("sub_agent", agent_id, "team"), ("sub_agent", agent_id, "root")}
    try:
        async with db.async_session_factory() as session, session.begin():
            for kind, key, scope in keep | remove:
                session.add(
                    ScopedResourceBindingModel(
                        provider=provider,
                        scope_type="group",
                        scope_id=scope,
                        resource_type=kind,
                        resource_id=key,
                        binding_action="remove" if scope == "root" else "add",
                    )
                )
        act_as(_member())
        assert (await agent_contract_client.delete(f"/api/v1/agents/{agent_id}")).status_code == 403
        assert await remaining() == keep | remove
        act_as(_admin())
        assert (await agent_contract_client.delete(f"/api/v1/agents/{agent_id}")).status_code == 204
        assert await remaining() == keep
        # A delayed scope setup request must not recreate the deleted agent's ownership.
        async with db.async_session_factory() as session, session.begin():
            with pytest.raises(ValueError, match="Agent no longer exists"):
                await upsert_scoped_resource_binding_in_session(
                    session,
                    provider=provider,
                    scope_type="group",
                    scope_id="team",
                    resource_type="sub_agent",
                    resource_id=agent_id,
                    binding_document={"scoped_creation": True},
                )
    finally:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(text("DELETE FROM scoped_resource_bindings WHERE provider = :p"), {"p": provider})


async def test_delete_rules(act_as, agent_contract_client: AsyncClient) -> None:
    act_as(_admin())
    main_id = await _main_agent_id(agent_contract_client)
    agent = await _create(agent_contract_client)

    act_as(_member())
    denied = await agent_contract_client.delete(f"/api/v1/agents/{agent['id']}")
    assert denied.status_code == 403
    assert denied.json()["code"] == "agent_configuration_forbidden"

    act_as(_admin())
    system = await agent_contract_client.delete(f"/api/v1/agents/{main_id}")
    assert system.status_code == 409
    assert system.json()["code"] == "agent_system_readonly"
    deleted = await agent_contract_client.delete(f"/api/v1/agents/{agent['id']}")
    assert deleted.status_code == 204, deleted.text
    gone = await agent_contract_client.get(f"/api/v1/agents/{agent['id']}")
    assert gone.status_code == 404
    sub_agents = await agent_contract_client.get(f"/api/v1/agents/{main_id}/sub-agents")
    assert agent["id"] not in {row["id"] for row in sub_agents.json()}


async def test_assigning_a_guardrail_again_takes_the_current_tenant_settings(
    act_as, agent_contract_client: AsyncClient
) -> None:
    act_as(_admin())
    setting_path = f"/api/v1/guardrails/{PII_GUARDRAIL_ID}"
    editable = ("replacement_message", "cadence", "check_every_n_messages", "on_violation")
    before = (await agent_contract_client.get(setting_path)).json()
    agent = await _create(agent_contract_client)
    assignment_path = f"/api/v1/agents/{agent['id']}/guardrails/{PII_GUARDRAIL_ID}"
    try:
        for edit in (
            {"replacement_message": "Remove the sensitive data.", "check_every_n_messages": 2},
            {"replacement_message": "Remove every credential.", "check_every_n_messages": 4},
        ):
            edited = await agent_contract_client.patch(setting_path, json=edit)
            assert edited.status_code == 200, edited.text
            current = {key: edited.json()[key] for key in editable}

            assigned = await agent_contract_client.put(assignment_path)
            assert assigned.status_code == 200, assigned.text
            assert {key: assigned.json()["assignment"][key] for key in editable} == current

            removed = await agent_contract_client.delete(assignment_path)
            assert removed.status_code == 204, removed.text
    finally:
        restored = await agent_contract_client.patch(setting_path, json={key: before[key] for key in editable})
        assert restored.status_code == 200, restored.text


async def test_reply_mode_survives_reload_and_rejects_invalid_changes(act_as, agent_contract_client):
    act_as(_admin())
    created = await _create(agent_contract_client, reply_mode="always")
    assert created["reply_mode"] == "always"
    url = f"/api/v1/agents/{created['id']}"
    saved = await agent_contract_client.patch(url, json={"reply_mode": "mentions_only"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["reply_mode"] == "mentions_only"
    for invalid in ("maybe", None):
        rejected = await agent_contract_client.patch(url, json={"reply_mode": invalid})
        assert rejected.status_code == 422
    assert (await agent_contract_client.get(url)).json()["reply_mode"] == "mentions_only"
