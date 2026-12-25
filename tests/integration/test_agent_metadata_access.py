"""Metadata reads preserve control-plane agent admission without runtime hydration."""

from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text

from agentflow_core.agents.agent import Agent as RuntimeAgent
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import (
    agents,
    artifact_types,
    conversations,
    guardrails,
    knowledge_bases_catalog,
    prompts,
    skills,
    tools,
)
from agentflow_core.app.middleware.auth import get_current_principal, get_current_user
from agentflow_core.context.tool_context import current_auth_principal, set_auth_principal
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import (
    Agent,
    AgentSkills,
    AgentSubagents,
    PromptBlock,
    PromptConfig,
    SkillModel,
)
from agentflow_core.decorators import agent
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
async def metadata_access_agents(processing_tenant, monkeypatch):
    """Own the rows and code-declared admin-only implementation."""
    db = await get_database()
    private_id, public_id, skill_id = str(uuid4()), str(uuid4()), uuid4()
    private_name = f"ProtectedMetadata{uuid4().hex}"
    AgentFactory.ensure_implementations_registered()

    @agent(name=private_name, admin_only=True, icon="cpu_chip")
    class ProtectedMetadataAgent(RuntimeAgent):
        """Test-owned administrator-only agent for metadata admission."""

    monkeypatch.setitem(AgentFactory._implementations, private_name, ProtectedMetadataAgent)
    async with db.async_session_factory() as session:
        session.add_all(
            [
                Agent(id=private_id, name=private_name, is_system_agent=True),
                Agent(id=public_id, name=f"PublicMetadata{uuid4().hex}", is_system_agent=False),
                SkillModel(id=skill_id, name=f"metadata-access-{uuid4().hex}", description="Owned access fixture"),
            ]
        )
        await session.flush()
        session.add_all([AgentSkills(agent_id=id, skill_id=skill_id) for id in (private_id, public_id)])
        await session.commit()
    return private_id, private_name, public_id, str(skill_id)


@pytest.mark.parametrize(
    ("token_scopes", "token_use", "allowed"),
    [((), None, False), (("agentflow:admin",), "runtime_session", False), (("agentflow:admin",), None, True)],
    ids=["ordinary-user", "runtime-with-admin-scope", "control-plane-admin"],
)
async def test_assigned_resource_reads_preserve_admin_agent_access(
    processing_tenant, metadata_access_agents, monkeypatch, token_scopes, token_use, allowed
):
    private_id, _private_name, public_id, skill_id = metadata_access_agents
    principal = authenticated_principal_fixture(
        user_id="metadata-access-reader", tenant_name=processing_tenant, token_scopes=token_scopes, token_use=token_use
    )

    async def verified_principal():
        set_auth_principal(principal)
        return principal

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("Metadata admission constructed an execution graph")

    monkeypatch.setattr(AgentFactory, "create_from_db", forbidden)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(conversations.router, prefix="/api/v1")
    for module in (skills, artifact_types, knowledge_bases_catalog, guardrails, agents):
        app.include_router(module.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = verified_principal
    app.dependency_overrides[get_current_principal] = verified_principal
    token = current_auth_principal.set(None)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            public = await client.get(f"/api/v1/agents/{public_id}/skills")
            assert public.status_code == 200, public.text
            assert [item["id"] for item in public.json()] == [skill_id]
            if allowed:
                private = await client.get(f"/api/v1/agents/{private_id}/skills")
                assert private.status_code == 200, private.text
                assert [item["id"] for item in private.json()] == [skill_id]
            else:
                paths = [
                    f"/api/v1/agents/{private_id}/{suffix}"
                    for suffix in ("skills", "artifact-types", "knowledge-bases", "guardrails")
                ] + [
                    f"/api/v1/agents/{private_id}",
                    f"/api/v1/conversations?agent_id={private_id}",
                    f"/api/v1/conversations/counts?agent_id={private_id}",
                ]
                for path in paths:
                    private = await client.get(path)
                    assert private.status_code == 403, private.text
                    expected_code = (
                        "domain_access_denied" if path.startswith("/api/v1/conversations") else "agent_admin_required"
                    )
                    assert private.json() == {
                        "code": expected_code,
                        "message": "Tenant admin permission required for this agent.",
                        "details": None,
                        "request_id": "unknown",
                        "detail": "Tenant admin permission required for this agent.",
                    }
    finally:
        current_auth_principal.reset(token)
    db = await get_database()
    assert db.engine.sync_engine.pool.checkedout() == 0


@pytest.mark.parametrize(
    "token_use", ["runtime_session", None], ids=["runtime-with-admin-scope", "control-plane-admin"]
)
async def test_child_metadata_reads_preserve_admin_agent_access(
    processing_tenant, metadata_access_agents, monkeypatch, token_use
):
    private_id, private_name, public_id, _skill_id = metadata_access_agents
    db = await get_database()
    block_name = f"protected_child_{uuid4().hex}"
    async with db.async_session_factory() as session:
        session.add(AgentSubagents(parent_id=public_id, child_id=private_id))
        session.add(PromptBlock(name=block_name, owner_agent_id=private_id, body="Protected child instructions"))
        session.add_all([PromptConfig(agent_id=agent_id, block_ids=[]) for agent_id in (private_id, public_id)])
        await session.commit()
    principal = authenticated_principal_fixture(
        user_id="child-metadata-reader",
        tenant_name=processing_tenant,
        token_scopes=("agentflow:admin",),
        token_use=token_use,
    )

    async def verified_principal():
        set_auth_principal(principal)
        return principal

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("Child metadata admission constructed an execution graph")

    monkeypatch.setattr(AgentFactory, "create_from_db", forbidden)
    app = FastAPI()
    app.include_router(prompts.router, prefix="/api/v1")
    app.include_router(tools.router, prefix="/api/v1")
    app.add_exception_handler(ApiError, api_error_handler)
    app.dependency_overrides[get_current_user] = verified_principal
    app.dependency_overrides[get_current_principal] = verified_principal
    token = current_auth_principal.set(None)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for lookup in (private_id,):
                response = await client.get(f"/api/v1/agents/{lookup}/prompt-blocks")
                if token_use == "runtime_session":
                    assert response.status_code == 403, response.text
                    assert response.json() == {
                        "request_id": response.headers["X-Request-ID"],
                        "code": "agent_admin_required",
                        "message": "Tenant admin permission required for this agent.",
                        "details": None,
                        "detail": "Tenant admin permission required for this agent.",
                    }
                else:
                    assert response.status_code == 200, response.text
                    blocks = {block["id"]: block for block in response.json()["blocks"]}
                    assert blocks[block_name]["body"] == "Protected child instructions"
            response = await client.get(f"/api/v1/agents/{private_id}/tools")
            if token_use == "runtime_session":
                assert response.status_code == 403, response.text
                assert response.json() == {
                    "request_id": response.headers["X-Request-ID"],
                    "code": "agent_admin_required",
                    "message": "Tenant admin permission required for this agent.",
                    "details": None,
                    "detail": "Tenant admin permission required for this agent.",
                }
            else:
                assert response.status_code == 200, response.text
                assert response.json() == []
            # The parentless Admin fallback must enforce the same child admission.
            async with db.async_session_factory() as session:
                await session.execute(
                    text("UPDATE agent_subagents SET archived_at = now() WHERE parent_id=:parent AND child_id=:child"),
                    {"parent": public_id, "child": private_id},
                )
                await session.commit()
            unassigned = await client.get(f"/api/v1/agents/{private_id}/prompt-blocks")
            if token_use == "runtime_session":
                assert unassigned.status_code == 403, unassigned.text
                assert unassigned.json() == {
                    "request_id": unassigned.headers["X-Request-ID"],
                    "code": "agent_admin_required",
                    "message": "Tenant admin permission required for this agent.",
                    "details": None,
                    "detail": "Tenant admin permission required for this agent.",
                }
            else:
                assert unassigned.status_code == 200, unassigned.text
                assert block_name in {block["id"] for block in unassigned.json()["blocks"]}
            # A public parent's prompt reads stay its own: the child's agent-owned block is not in them.
            parent = await client.get(f"/api/v1/agents/{public_id}/prompt-blocks")
            assert parent.status_code == 200, parent.text
            assert block_name not in {block["id"] for block in parent.json()["blocks"]}
    finally:
        current_auth_principal.reset(token)
    assert db.engine.sync_engine.pool.checkedout() == 0
