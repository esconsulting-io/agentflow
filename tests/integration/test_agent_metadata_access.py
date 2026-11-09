"""Metadata reads preserve control-plane agent admission without runtime hydration."""

from itertools import product
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text

from app.api_errors import ApiError, api_error_handler
from app.endpoints import (
    artifact_types,
    conversations,
    guardrails,
    knowledge_bases_catalog,
    management,
    prompts,
    skills,
    subagents,
)
from app.middleware.auth0_middleware import get_current_principal, get_current_user
from framework.agents.agent import Agent as RuntimeAgent
from framework.agents.agent_factory import AgentFactory
from framework.context.tool_context import current_auth_principal, set_auth_principal
from framework.database.connection import get_database
from framework.database.migration_models import Agent, AgentSkills, AgentSubagents, PromptBlock, SkillModel
from framework.decorators import agent
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
async def metadata_access_agents(processing_tenant, monkeypatch):
    """Own the rows and code-declared admin-only implementation."""
    db = await get_database()
    private_id, public_id, skill_id = str(uuid4()), str(uuid4()), uuid4()
    private_name = f"ProtectedMetadata{uuid4().hex}"
    AgentFactory.ensure_implementations_registered()

    @agent(name=private_name, admin_only=True)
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
    # Match the application's static conversation prefix before /agent/{id}.
    app.include_router(conversations.agent_conversations_router, prefix="/api/v1")
    app.include_router(conversations.router, prefix="/api/v1")
    for module in (skills, artifact_types, knowledge_bases_catalog, guardrails, management):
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
                    f"/api/v1/agent/{private_id}",
                    f"/api/v1/agent/{private_id}/config",
                    f"/api/v1/conversations?agent_id={private_id}",
                    f"/api/v1/conversations/counts?agent_id={private_id}",
                    f"/api/v1/agent/conversations?agent_id={private_id}",
                ]
                for path in paths:
                    private = await client.get(path)
                    assert private.status_code == 403, private.text
                    assert private.json() == (
                        {
                            "code": "permission_denied",
                            "message": "Tenant admin permission required for this agent.",
                            "details": None,
                        }
                        if path.endswith(("/skills", "/artifact-types", "/knowledge-bases", "/guardrails"))
                        else {"detail": "Tenant admin permission required for this agent."}
                    )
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
    app.include_router(subagents.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = verified_principal
    app.dependency_overrides[get_current_principal] = verified_principal
    token = current_auth_principal.set(None)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for lookup in (private_id, private_name):
                response = await client.get(f"/api/v1/agent/{public_id}/subagents/{lookup}/prompts/blocks")
                if token_use == "runtime_session":
                    assert response.status_code == 403, response.text
                    assert response.json() == {"detail": "Tenant admin permission required for this agent."}
                else:
                    assert response.status_code == 200, response.text
                    blocks = {block["id"]: block for block in response.json()["blocks"]}
                    assert blocks[block_name]["body"] == "Protected child instructions"
            for route, lookup in product(("tools", "available-tools"), (private_id, private_name)):
                response = await client.get(f"/api/v1/agent/{public_id}/subagents/{lookup}/{route}")
                if token_use == "runtime_session":
                    assert response.status_code == 403, response.text
                    assert response.json() == {"detail": "Tenant admin permission required for this agent."}
                else:
                    assert response.status_code == 200, response.text
                    if route == "tools":
                        assert response.json() == []
                    else:
                        assert response.json()["tools"] == []
                        assert response.json()["total"] == 0
            # The parentless Admin fallback must enforce the same child admission.
            async with db.async_session_factory() as session:
                await session.execute(
                    text("UPDATE agent_subagents SET is_active=false WHERE parent_id=:parent AND child_id=:child"),
                    {"parent": public_id, "child": private_id},
                )
                await session.commit()
            unassigned = await client.get(f"/api/v1/agent/{public_id}/subagents/{private_id}/prompts/blocks")
            if token_use == "runtime_session":
                assert unassigned.status_code == 403, unassigned.text
                assert unassigned.json() == {"detail": "Tenant admin permission required for this agent."}
            else:
                assert unassigned.status_code == 200, unassigned.text
                assert block_name in {block["id"] for block in unassigned.json()["blocks"]}
            # Parent admission cannot be replaced with a child-only check.
            parent = await client.get(f"/api/v1/agent/{private_id}/subagents/{public_id}/prompts/blocks")
            if token_use == "runtime_session":
                assert parent.status_code == 403, parent.text
                assert parent.json() == {"detail": "Tenant admin permission required for this agent."}
            else:
                assert parent.status_code == 200, parent.text
                assert block_name not in {block["id"] for block in parent.json()["blocks"]}
    finally:
        current_auth_principal.reset(token)
    assert db.engine.sync_engine.pool.checkedout() == 0
