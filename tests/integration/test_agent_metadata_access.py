"""Metadata reads preserve control-plane agent admission without runtime hydration."""

from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from agents.resource_author_agent import ResourceAuthorAgent
from app.endpoints import agent_guardrails, artifact_types, knowledge_bases_catalog, skills
from app.middleware.auth0_middleware import get_current_user
from framework.agents.agent_factory import AgentFactory
from framework.context.tool_context import current_auth_principal, set_auth_principal
from framework.database.connection import get_database
from framework.database.migration_models import Agent, AgentSkills, SkillModel
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
async def metadata_access_agents(processing_tenant, monkeypatch):
    """Own the rows and use a real code-declared admin-only implementation."""
    db = await get_database()
    private_id, public_id, skill_id = str(uuid4()), str(uuid4()), uuid4()
    private_name = f"ProtectedMetadata{uuid4().hex}"
    AgentFactory.ensure_implementations_registered()
    monkeypatch.setitem(AgentFactory._implementations, private_name, ResourceAuthorAgent)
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
    for module in (skills, artifact_types, knowledge_bases_catalog, agent_guardrails):
        app.include_router(module.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = verified_principal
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
                for suffix in ("skills", "artifacts", "knowledge-bases", "guardrails"):
                    private = await client.get(f"/api/v1/agents/{private_id}/{suffix}")
                    assert private.status_code == 403, private.text
                    assert private.json() == {"detail": "Tenant admin permission required for this agent."}
    finally:
        current_auth_principal.reset(token)
    db = await get_database()
    assert db.engine.sync_engine.pool.checkedout() == 0
