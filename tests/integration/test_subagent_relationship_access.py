"""Sub-agent links and agent reads obey the same code-owned agent policy as direct reads."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa
from sqlalchemy import delete, event, select, update

from agentflow_core.agent_configuration_errors import AgentNotAssignableError
from agentflow_core.agents.agent import Agent as RuntimeAgent
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.configuration_service import AgentConfigurationService
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import agents
from agentflow_core.app.middleware.auth import get_current_principal, get_current_user
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.catalog import agent_catalog_service
from agentflow_core.context.tool_context import current_auth_principal, set_auth_principal
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import Agent, AgentSubagents
from agentflow_core.decorators import agent
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
async def relationship_catalog(processing_tenant, monkeypatch):
    db = await get_database()
    prefix = f"relationship-{uuid4().hex}"
    ids = {
        key: str(uuid4())
        for key in (
            "parent",
            "hidden_parent",
            "inactive_parent",
            "other",
            "orphan",
            "disabled",
            "grandchild",
            "hidden_grandchild",
        )
    }
    public = [str(uuid4()) for _ in range(25)]
    private = [str(uuid4()) for _ in range(25)]
    hidden = {ids["hidden_parent"], ids["hidden_grandchild"], *private}
    names = {id_: f"{prefix}-{index}" for index, id_ in enumerate([*ids.values(), *public, *private])}
    # The fixture owns convergence, including its required root marker; it does
    # not consume or rename another test's MainAgent row in the shared database.
    monkeypatch.setattr(agent_catalog_service, "MAIN_AGENT_NAME", names[ids["parent"]])

    @agent(name=f"{prefix}-protected", admin_only=True, icon="cpu_chip")
    class ProtectedRelationshipAgent(RuntimeAgent):
        """Owned code policy, independent of installed extension agents."""

    AgentFactory.ensure_implementations_registered()
    for id_ in hidden:
        monkeypatch.setitem(AgentFactory._implementations, names[id_], ProtectedRelationshipAgent)
    registry = DatabaseBackedRegistry()
    monkeypatch.setattr(registry, "ensure_tenant_ready", AsyncMock())
    monkeypatch.setattr(agents, "get_agent_registry", lambda: registry)
    try:
        async with db.async_session_factory() as session, session.begin():
            session.add_all(
                [
                    Agent(
                        id=id_,
                        name=name,
                        is_system_agent=id_ in hidden,
                        archived_at=None if id_ != ids["inactive_parent"] else datetime.now(UTC),
                    )
                    for id_, name in names.items()
                ]
            )
            await session.flush()
            session.add_all([AgentSubagents(parent_id=ids["parent"], child_id=id_) for id_ in [*public, *private]])
            session.add_all(
                [
                    AgentSubagents(parent_id=ids["hidden_parent"], child_id=public[0]),
                    AgentSubagents(parent_id=ids["inactive_parent"], child_id=public[0]),
                    AgentSubagents(parent_id=public[0], child_id=ids["grandchild"]),
                    AgentSubagents(parent_id=public[0], child_id=ids["hidden_grandchild"]),
                    AgentSubagents(parent_id=ids["parent"], child_id=ids["disabled"], archived_at=datetime.now(UTC)),
                ]
            )
        yield db, ids, public, private, names
    finally:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(delete(AgentSubagents).where(AgentSubagents.parent_id.in_(names)))
            await session.execute(delete(AgentSubagents).where(AgentSubagents.child_id.in_(names)))
            await session.execute(delete(Agent).where(Agent.id.in_(names)))


@pytest.fixture(params=["user", "admin", "runtime-admin"])
async def relationship_reader(request, processing_tenant):
    caller = request.param
    principal = authenticated_principal_fixture(
        user_id="relationship-reader",
        tenant_name=processing_tenant,
        token_scopes=("agentflow:admin",) if caller != "user" else (),
        token_use="runtime_session" if caller == "runtime-admin" else None,
    )

    async def verified():
        set_auth_principal(principal)
        return principal

    app = FastAPI()
    app.include_router(agents.router, prefix="/api/v1")
    app.add_exception_handler(ApiError, api_error_handler)
    app.dependency_overrides[get_current_user] = verified
    app.dependency_overrides[get_current_principal] = verified
    token = current_auth_principal.set(None)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, caller == "admin", caller != "user"
    finally:
        current_auth_principal.reset(token)


async def test_sub_agent_list_reads_one_snapshot_without_roundtrip_growth(relationship_catalog, relationship_reader):
    db, ids, public, private, _names = relationship_catalog
    client, admin, _scoped_admin = relationship_reader
    queries, leases = [], []
    engine = db.engine.sync_engine

    def query(_conn, _cursor, statement, *_args):
        queries.append(statement)

    def checkout(*_args):
        leases.append(1)

    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    try:
        budgets = []
        for count in (1, 25):
            async with db.async_session_factory() as session, session.begin():
                await session.execute(
                    update(Agent)
                    .where(Agent.id.in_([*public, *private]))
                    .values(
                        archived_at=sa.case(
                            (Agent.id.in_([*public[:count], *private[:count]]), None), else_=sa.func.now()
                        )
                    )
                )
            queries.clear()
            leases.clear()
            response = await client.get(f"/api/v1/agents/{ids['parent']}/sub-agents")
            assert response.status_code == 200, response.text
            expected = set(public[:count]) | (set(private[:count]) if admin else set())
            assert {row["id"] for row in response.json()} == expected
            assert all(sql.lstrip().upper().startswith(("SELECT", "WITH")) for sql in queries)
            budgets.append((len(queries), len(leases)))
            assert engine.pool.checkedout() == 0
        assert budgets[0] == budgets[1]
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)


async def test_agent_detail_preserves_agent_admission(relationship_catalog, relationship_reader):
    _db, _ids, public, private, names = relationship_catalog
    client, admin, _scoped_admin = relationship_reader
    public_response = await client.get(f"/api/v1/agents/{public[0]}")
    assert public_response.status_code == 200, public_response.text
    assert public_response.json()["name"] == names[public[0]]
    private_response = await client.get(f"/api/v1/agents/{private[0]}")
    assert private_response.status_code == (200 if admin else 403), private_response.text
    if admin:
        assert private_response.json()["name"] == names[private[0]]
    else:
        assert private_response.json()["code"] == "agent_admin_required"


@pytest.mark.parametrize("surface", ["detail", "list", "sub-agents"])
async def test_agent_projection_omits_hidden_parents_and_child_counts(
    relationship_catalog, relationship_reader, surface
):
    _db, ids, public, _private, _names = relationship_catalog
    client, admin, _scoped_admin = relationship_reader
    target = public[0]
    path = {
        "detail": f"/api/v1/agents/{target}",
        "list": "/api/v1/agents",
        "sub-agents": f"/api/v1/agents/{ids['parent']}/sub-agents",
    }[surface]
    response = await client.get(path)
    assert response.status_code == 200, response.text
    row = response.json() if surface == "detail" else next(row for row in response.json() if row["id"] == target)
    assert {parent["id"] for parent in row["agents"]} == (
        {ids["parent"], ids["hidden_parent"]} if admin else {ids["parent"]}
    )
    assert row["sub_agent_count"] == (2 if admin else 1)


@pytest.mark.usefixtures("processing_tool_catalog")
async def test_sub_agent_links_are_present_or_absent(relationship_catalog, relationship_reader, monkeypatch):
    db, ids, public, _private, names = relationship_catalog
    client, admin, _scoped_admin = relationship_reader
    inactive = await client.get(f"/api/v1/agents/{ids['inactive_parent']}/sub-agents")
    assert inactive.status_code == 404, inactive.text
    assert inactive.json()["code"] == "agent_not_found"
    listing = await client.get(f"/api/v1/agents/{ids['parent']}/sub-agents")
    assert listing.status_code == 200, listing.text
    listed = {row["id"] for row in listing.json()}
    assert ids["disabled"] not in listed
    assert ids["orphan"] not in listed
    # Only the agent's creator or a tenant admin acting directly (not a runtime session) changes its sub-agents.
    assigned = await client.put(f"/api/v1/agents/{ids['other']}/sub-agents/{ids['orphan']}")
    assert assigned.status_code == (200 if admin else 403), assigned.text
    if admin:
        assert {parent["id"] for parent in assigned.json()["agents"]} == {ids["other"]}
        removed = await client.delete(f"/api/v1/agents/{ids['other']}/sub-agents/{ids['orphan']}")
        assert removed.status_code == 204, removed.text
        again = await client.delete(f"/api/v1/agents/{ids['other']}/sub-agents/{ids['orphan']}")
        assert again.status_code == 204, again.text
        listing = await client.get(f"/api/v1/agents/{ids['other']}/sub-agents")
        assert listing.json() == []

        @agent(name=names[ids["orphan"]], icon="cpu_chip")
        class IndependentRoot(RuntimeAgent):
            """A code-owned root can be invoked directly but cannot run as a tool."""

        monkeypatch.setitem(AgentFactory._implementations, names[ids["orphan"]], IndependentRoot)
        async with db.async_session_factory() as session, session.begin():
            await session.execute(update(Agent).where(Agent.id == ids["orphan"]).values(is_system_agent=True))
        refused = await client.put(f"/api/v1/agents/{ids['other']}/sub-agents/{ids['orphan']}")
        assert refused.status_code == 409, refused.text
        assert refused.json()["code"] == "agent_not_assignable"
        with pytest.raises(AgentNotAssignableError, match="cannot be assigned as a sub-agent"):
            await AgentConfigurationService.assign_sub_agent(ids["other"], ids["orphan"])
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    select(AgentSubagents.live()).where(
                        AgentSubagents.parent_id == ids["other"], AgentSubagents.child_id == ids["orphan"]
                    )
                )
                is False
            )
        # A previous writer could accept this unloadable edge; its removal must remain available.
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                update(AgentSubagents)
                .where(AgentSubagents.parent_id == ids["other"], AgentSubagents.child_id == ids["orphan"])
                .values(archived_at=None)
            )
        cleaned = await client.delete(f"/api/v1/agents/{ids['other']}/sub-agents/{ids['orphan']}")
        assert cleaned.status_code == 204, cleaned.text
        listing = await client.get(f"/api/v1/agents/{ids['other']}/sub-agents")
        assert listing.json() == []
    missing = await client.get(f"/api/v1/agents/{uuid4()}/sub-agents")
    assert missing.status_code == 404, missing.text
