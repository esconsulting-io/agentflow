"""Northwind through member discovery, signed exchange, admin browsing and personal memory."""

import json
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
import pytest

from agentflow_core.agent_catalog import shared_registry
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import agents, conversations, member_access, memory, runtime_auth
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.config.settings import settings
from agentflow_core.context.tool_context import set_auth_principal
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.execution.runtime_partition import PersonalScopePartitionRequired
from agentflow_core.extensions import AgentFlowAPI
from agentflow_core.identity.plugin_adapter import to_plugin_auth_principal
from agentflow_core.identity.scope_partition import canonical_scope_partition
from agentflow_core.memory.prompt_memory import list_prompt_core_memories
from agentflow_core.plugins.registry import plugin_registry
from examples.northwind_extension.northwind_extension import extension
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
def northwind(processing_tenant, monkeypatch):
    monkeypatch.setattr(extension, "TENANT", processing_tenant)
    for kind in ("ADMIN_AUTH", "RUNTIME_AUTH", "SCOPE_DIRECTORY", "SCOPE_RESOLVER", "TENANT_MAPPING"):
        monkeypatch.setattr(settings, f"AGENTFLOW_{kind}_PROVIDER", "northwind")
    monkeypatch.setattr(settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
    monkeypatch.setattr(settings, "AGENTFLOW_RUNTIME_SESSION_SECRET", SecretStr(uuid4().hex))

    people = {
        token: authenticated_principal_fixture(user_id=name, tenant_name=tenant, token_scopes=["agentflow:admin"])
        for token, name, tenant in (
            ("ana", "ana", processing_tenant),
            ("sam", "sam", processing_tenant),
            ("foreign", "ana", "other"),
        )
    }

    class TestIdentity:
        async def authenticate(self, *, token, **kwargs):
            return to_plugin_auth_principal(people[token]) if token in people else None

    snapshot = plugin_registry.snapshot()
    try:
        extension.setup(AgentFlowAPI())
        plugin_registry.register_provider("admin_auth", "northwind", TestIdentity())
        plugin_registry.register_provider("runtime_auth", "northwind", TestIdentity())
        yield people
    finally:
        plugin_registry.restore(snapshot)


def ref(kind, key):
    return {"provider": "northwind", "scopeType": kind, "scopeId": key}


async def test_northwind(processing_tenant, northwind, monkeypatch):
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    for module in (member_access, runtime_auth, conversations, memory):
        app.include_router(module.router, prefix="/api/v1")
    ana = northwind["ana"]
    lyon = [ref("region", "europe"), ref("plant", "lyon")]
    austin = [ref("region", "americas"), ref("plant", "austin")]
    headers = {
        "x-agentflow-scope-provider": "northwind",
        "x-agentflow-scope-type": "plant",
        "x-agentflow-scope-id": "lyon",
    }
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test/api/v1/", headers={"authorization": "Bearer ana"}
    ) as client:
        for person, path in (("ana", lyon), ("sam", austin)):
            client.headers["authorization"] = f"Bearer {person}"
            roots = await client.get("scopes")
            assert roots.status_code == 200, roots.text
            assert [(row["id"], row["can_enter"]) for row in roots.json()["levels"]] == [
                ("region", False),
                ("plant", True),
            ]
            assert [row["ref"]["scope_id"] for row in roots.json()["items"]] == [path[0]["scopeId"]]
            plants = await client.get("scopes", params={"parent_type": "region", "parent_id": path[0]["scopeId"]})
            assert [row["ref"]["scope_id"] for row in plants.json()["items"]] == [path[1]["scopeId"]]
            entered = await client.post("auth/runtime/exchange", json={"scope": path[1]})
            assert entered.status_code == 200, entered.text
            assert entered.json()["accessToken"] and entered.json()["tenant"] == processing_tenant
            assert [row["scopeId"] for row in entered.json()["scopedContext"]["scopePath"]] == [
                r["scopeId"] for r in path
            ]

        client.headers["authorization"] = "Bearer ana"
        for token, scope, status in (
            ("ana", {**lyon[1], "provider": "forged"}, 401),
            ("ana", austin[1], 401),
            ("ana", lyon[0], 400),
            ("foreign", lyon[1], 401),
        ):
            denied = await client.post("auth/runtime/exchange", json={"scope": scope, "token": token})
            assert denied.status_code == status, denied.text

        hidden = await client.get("scopes?parent_type=region&parent_id=americas")
        assert hidden.json()["items"] == []
        own, _ = [
            await ConversationService.create_conversation(
                owner_user_id=ana.user_id, scope_partition_key=canonical_scope_partition(processing_tenant, path)
            )
            for path in (lyon, austin)
        ]
        page = await client.get("conversations?scope=tenant", headers=headers)
        assert page.status_code == 200, page.text
        assert [row["id"] for row in page.json()["conversations"]] == [own.id]
        forged = await client.get(
            "conversations?scope=tenant",
            headers={**headers, "x-agentflow-scope-path": json.dumps([austin[0], lyon[1]])},
        )
        assert forged.status_code == 403, forged.text

        saved = await client.post("memories", headers=headers, json={"content": "Use oak"})
        assert saved.status_code == 201, saved.text
        set_auth_principal(ana.model_copy(update={"runtime_provider": "northwind", "runtime_scope_path": tuple(lyon)}))
        memories = await list_prompt_core_memories(
            ana.user_id, agent_id=None, include_user_core=True, include_agent_core=False
        )
        assert [row.content for row in memories] == ["Use oak"]

        # A policy veto must still win when the directory and tenant mapping allow Lyon.
        def deny(**kwargs):
            raise PermissionError

        resolver = plugin_registry.get_scope_resolver("northwind")
        monkeypatch.setattr(resolver, "require_personal_scope_partition", deny)
        with pytest.raises(PersonalScopePartitionRequired):
            await list_prompt_core_memories(
                ana.user_id, agent_id=None, include_user_core=True, include_agent_core=False
            )
        monkeypatch.setattr(resolver, "authorize_personal_scope", deny)
        assert (await client.get("memories", headers=headers)).status_code == 403
        monkeypatch.setattr(resolver, "conversation_read_scope", deny)
        assert (await client.get("conversations?scope=tenant", headers=headers)).status_code == 403

        foreign = await client.get("scopes", headers={"authorization": "Bearer foreign"})
        assert foreign.json()["items"] == []


@pytest.mark.prepared_catalog("OPENAI_API_KEY")
async def test_plant_session_keeps_sign_in_identity_across_refresh(processing_tenant, northwind, monkeypatch):
    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", DatabaseBackedRegistry(cache_enabled=False))
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    for module in (runtime_auth, agents, conversations):
        app.include_router(module.router, prefix="/api/v1")

    ana = northwind["ana"]
    plant = ref("plant", "lyon")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/v1/") as client:
        entered = await client.post("auth/runtime/exchange", json={"token": "ana", "scope": plant})
        assert entered.status_code == 200, entered.text
        client.headers["authorization"] = f"Bearer {entered.json()['accessToken']}"
        listed = await client.get("agents")
        assert listed.status_code == 200, listed.text
        assert entered.json()["scopedContext"]["provider"] == "northwind"
        agent_id = next(row["id"] for row in listed.json() if row["name"] == "MainAgent")

        refreshed = await client.post("auth/runtime/refresh")
        assert refreshed.status_code == 200, refreshed.text
        assert refreshed.json()["sessionFamily"] == entered.json()["sessionFamily"]
        client.headers["authorization"] = f"Bearer {refreshed.json()['accessToken']}"
        created = await client.post("conversations", json={"agent_id": agent_id})
        assert created.status_code == 200, created.text
        saved = await ConversationService.get_conversation(created.json()["conversation"]["id"])
        assert saved is not None and saved.owner_user_id == ana.user_id
        assert saved.scope_partition_key == canonical_scope_partition(
            processing_tenant, [ref("region", "europe"), plant]
        )

        monkeypatch.delitem(extension.GRANTS, (ana.identity.provider, ana.identity.issuer, ana.identity.subject))
        denied = await client.get("agents")
        assert denied.status_code == 401 and denied.json()["code"] == "runtime_scope_invalid"
