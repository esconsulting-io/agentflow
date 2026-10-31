"""Nested metadata obeys the same code-owned agent policy as direct reads."""

from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import delete, event, update

from app.endpoints import management, meta, subagents
from app.middleware.auth0_middleware import get_current_principal, get_current_user
from config.settings import settings
from framework.agents.agent import Agent as RuntimeAgent
from framework.agents.agent_factory import AgentFactory
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.context.tool_context import current_auth_principal, set_auth_principal
from framework.database.connection import get_database
from framework.database.migration_models import Agent, AgentSubagents
from framework.decorators import agent
from framework.services import agent_catalog_service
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

    @agent(name=f"{prefix}-protected", admin_only=True)
    class ProtectedRelationshipAgent(RuntimeAgent):
        """Owned code policy, independent of installed extension agents."""

    AgentFactory.ensure_implementations_registered()
    for id_ in hidden:
        monkeypatch.setitem(AgentFactory._implementations, names[id_], ProtectedRelationshipAgent)
    monkeypatch.setattr(settings, "DEV_AUTH_BYPASS", False)
    registry = DatabaseBackedRegistry()
    monkeypatch.setattr(registry, "ensure_tenant_ready", AsyncMock())
    monkeypatch.setattr(meta, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(subagents, "get_agent_registry", lambda: registry)
    try:
        async with db.async_session_factory() as session, session.begin():
            session.add_all(
                [
                    Agent(id=id_, name=name, is_system_agent=id_ in hidden, is_active=id_ != ids["inactive_parent"])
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
                    AgentSubagents(parent_id=ids["parent"], child_id=ids["disabled"], is_active=False),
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
    for module in (management, meta, subagents):
        app.include_router(module.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = verified
    app.dependency_overrides[get_current_principal] = verified
    token = current_auth_principal.set(None)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, caller == "admin", caller != "user"
    finally:
        current_auth_principal.reset(token)


async def test_child_list_filters_before_assignment_reads_without_roundtrip_growth(
    relationship_catalog, relationship_reader, monkeypatch
):
    db, ids, public, private, names = relationship_catalog
    client, admin, _scoped_admin = relationship_reader
    queries, leases, assignment_inputs = [], [], []
    engine = db.engine.sync_engine
    original = subagents._load_list_sub_agent_assignments

    async def load(db, agent_ids, **kwargs):
        assignment_inputs.append(set(agent_ids))
        return await original(db, agent_ids, **kwargs)

    monkeypatch.setattr(subagents, "_load_list_sub_agent_assignments", load)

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
                    .values(is_active=Agent.id.in_([*public[:count], *private[:count]]))
                )
            queries.clear()
            leases.clear()
            assignment_inputs.clear()
            response = await client.get(f"/api/v1/agent/{ids['parent']}/subagents")
            assert response.status_code == 200, response.text
            expected = set(public[:count]) | (set(private[:count]) if admin else set())
            assert {row["id"] for row in response.json()} == expected
            assert assignment_inputs == [expected]
            assert all(sql.lstrip().upper().startswith(("SELECT", "WITH")) for sql in queries)
            budgets.append((len(queries), len(leases)))
            assert engine.pool.checkedout() == 0
        assert budgets[0] == budgets[1]
        assert budgets[0][1] == 1
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)


@pytest.mark.parametrize("suffix", ["", "/config"])
async def test_child_detail_and_config_preserve_agent_admission(relationship_catalog, relationship_reader, suffix):
    _db, ids, public, private, names = relationship_catalog
    client, admin, _scoped_admin = relationship_reader
    public_response = await client.get(f"/api/v1/agent/{ids['parent']}/subagents/{public[0]}{suffix}")
    assert public_response.status_code == 200, public_response.text
    assert public_response.json()["name"] == names[public[0]]
    private_response = await client.get(f"/api/v1/agent/{ids['parent']}/subagents/{private[0]}{suffix}")
    assert private_response.status_code == (200 if admin else 403), private_response.text
    assert (
        private_response.json()["name"] == names[private[0]]
        if admin
        else private_response.json() == {"detail": "Tenant admin permission required for this agent."}
    )


@pytest.mark.parametrize("surface", ["nested-config", "parent-ids", "detail", "config", "list"])
async def test_relationship_projection_omits_hidden_parent_ids_and_child_counts(
    relationship_catalog, relationship_reader, surface
):
    _db, ids, public, _private, _names = relationship_catalog
    client, admin, _scoped_admin = relationship_reader
    target = public[0]
    path = {
        "nested-config": f"/api/v1/agent/{ids['parent']}/subagents/{target}/config",
        "parent-ids": f"/api/v1/agent/{ids['parent']}/subagents/{target}/config",
        "detail": f"/api/v1/agent/{target}",
        "config": f"/api/v1/agent/{target}/config",
        "list": "/api/v1/agents",
    }[surface]
    response = await client.get(path)
    assert response.status_code == 200, response.text
    row = next(row for row in response.json() if row["id"] == target) if surface == "list" else response.json()
    if surface == "parent-ids":
        assert set(row["parent_ids"]) == ({ids["parent"], ids["hidden_parent"]} if admin else {ids["parent"]})
    else:
        assert row["sub_agent_count"] == (2 if admin else 1)


@pytest.mark.parametrize("suffix", ["", "/config"])
async def test_parent_policy_activity_and_strict_relationship_are_preserved(
    relationship_catalog, relationship_reader, suffix
):
    _db, ids, public, _private, _names = relationship_catalog
    client, admin, scoped_admin = relationship_reader
    private_parent = await client.get(f"/api/v1/agent/{ids['hidden_parent']}/subagents/{public[0]}{suffix}")
    assert private_parent.status_code == (200 if admin else 403), private_parent.text
    inactive = await client.get(f"/api/v1/agent/{ids['inactive_parent']}/subagents/{public[0]}{suffix}")
    assert inactive.status_code == 404, inactive.text
    unrelated = await client.get(f"/api/v1/agent/{ids['other']}/subagents/{public[0]}{suffix}")
    # Existing signed admin scope controls the disabled/unassigned fallback;
    # the separate code-owned agent policy still excludes protected identities.
    assert unrelated.status_code == (404 if scoped_admin or not suffix else 403), unrelated.text
    missing = await client.get(f"/api/v1/agent/{ids['parent']}/subagents/{uuid4()}{suffix}")
    assert missing.status_code == 404, missing.text


async def test_disabled_relationship_and_unassigned_admin_fallback_are_preserved(
    relationship_catalog, relationship_reader
):
    _db, ids, _public, private, _names = relationship_catalog
    client, admin, scoped_admin = relationship_reader
    listing = await client.get(f"/api/v1/agent/{ids['parent']}/subagents?include_disabled=true")
    assert listing.status_code == (200 if scoped_admin else 403), listing.text
    if scoped_admin:
        listed = {row["id"] for row in listing.json()}
        assert {ids["disabled"], ids["orphan"]} <= listed
        assert set(private) <= listed if admin else set(private).isdisjoint(listed)
    for target in (ids["disabled"], ids["orphan"]):
        response = await client.get(f"/api/v1/agent/{ids['parent']}/subagents/{target}/config")
        assert response.status_code == (200 if scoped_admin else 403), response.text
