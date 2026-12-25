"""Resource associations obey the same agent visibility as direct metadata."""

from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import delete, event, func, select, text

from agentflow_core.agents.agent import Agent as RuntimeAgent
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.app.endpoints import artifact_types, knowledge_bases, skills
from agentflow_core.app.middleware.auth import get_current_principal, get_current_user
from agentflow_core.context.tool_context import current_auth_principal, set_auth_principal
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import (
    Agent,
    AgentArtifacts,
    AgentKnowledgeBases,
    AgentSkills,
    ArtifactModel,
    KnowledgeBaseModel,
    SkillModel,
)
from agentflow_core.decorators import agent
from agentflow_core.knowledge.kb_persistence import build_kb_config_dict
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


def _agent_names(row: dict) -> list[str]:
    """Skills list agents as ``{id, name}`` refs; the other catalogs still list agent names."""
    return [agent if isinstance(agent, str) else agent["name"] for agent in row["agents"]]


@pytest.mark.parametrize("kind", ["skill", "artifact_type", "knowledge_base"])
@pytest.mark.parametrize("caller", ["user", "admin", "runtime-admin"])
async def test_catalog_associations_filter_private_agents_without_roundtrip_growth(
    processing_tenant, monkeypatch, kind, caller
):
    """No protected agent names via resources; full admin/public names survive."""
    AgentFactory.ensure_implementations_registered()
    db = await get_database()
    prefix = f"association-{uuid4().hex}"
    public_ids = [str(uuid4()), str(uuid4())]
    public_names = [f"{prefix}-public-{index}" for index in range(2)]
    private_ids = [str(uuid4()) for _ in range(25)]
    private_names = [f"{prefix}-private-{index}" for index in range(25)]
    resource_ids = [uuid4() for _ in range(25)]
    index_by_id = {str(id_): index for index, id_ in enumerate(resource_ids)}
    models = {"skill": SkillModel, "artifact_type": ArtifactModel, "knowledge_base": KnowledgeBaseModel}
    assignments = {"skill": AgentSkills, "artifact_type": AgentArtifacts, "knowledge_base": AgentKnowledgeBases}
    columns = {"skill": "skill_id", "artifact_type": "artifact_id", "knowledge_base": "knowledge_base_id"}
    tables = {"skill": "skills", "artifact_type": "artifacts", "knowledge_base": "knowledge_bases"}
    paths = {"skill": "skills", "artifact_type": "artifact-types", "knowledge_base": "knowledge-bases"}
    kb_config = build_kb_config_dict(
        make_knowledge_base(name=prefix, description="Owned fixture", tenant=processing_tenant)
    )

    @agent(name=f"{prefix}-protected-fixture", admin_only=True, icon="cpu_chip")
    class ProtectedCatalogAgent(RuntimeAgent):
        """Test-owned policy fixture independent of extension implementations."""

    async def unrelated_flags(session):
        return (
            await session.execute(
                select(
                    models[kind].id,
                    models[kind].live(),
                )
                .where(models[kind].id.not_in(resource_ids))
                .order_by(models[kind].id)
            )
        ).all()

    async with db.async_session_factory() as session:
        original_flags = await unrelated_flags(session)
    try:
        for name in private_names:
            monkeypatch.setitem(AgentFactory._implementations, name, ProtectedCatalogAgent)
        async with db.async_session_factory() as session:
            session.add_all(
                [
                    Agent(id=id_, name=name, is_system_agent=False)
                    for id_, name in zip(public_ids, public_names, strict=True)
                ]
            )
            session.add_all(
                [
                    Agent(id=id_, name=name, is_system_agent=True)
                    for id_, name in zip(private_ids, private_names, strict=True)
                ]
            )
            for index, id_ in enumerate(resource_ids):
                values = {"id": id_, "name": f"{prefix}-{index}", "description": "Owned metadata fixture"}
                if kind == "artifact_type":
                    values.update(label="Owned fixture", body="Fixture instructions")
                elif kind == "knowledge_base":
                    values.update(config=kb_config, is_public=True, published_at=func.now())
                session.add(models[kind](**values))
            await session.flush()
            for index, resource_id in enumerate(resource_ids):
                for agent_id in [*public_ids, private_ids[index]]:
                    session.add(assignments[kind](agent_id=agent_id, **{columns[kind]: resource_id}))
            await session.commit()

        principal = authenticated_principal_fixture(
            user_id="catalog-association-reader",
            tenant_name=processing_tenant,
            token_scopes=("agentflow:admin",) if caller != "user" else (),
            token_use="runtime_session" if caller == "runtime-admin" else None,
        )

        async def verified():
            set_auth_principal(principal)
            return principal

        app = FastAPI()
        for module in (skills, artifact_types, knowledge_bases):
            app.include_router(module.router, prefix="/api/v1")
        app.dependency_overrides[get_current_user] = verified
        app.dependency_overrides[get_current_principal] = verified
        statements, leases = [], []

        def query(_conn, _cursor, statement, *_args):
            statements.append(statement)

        def checkout(*_args):
            leases.append(1)

        engine = db.engine.sync_engine
        event.listen(engine, "before_cursor_execute", query)
        event.listen(engine, "checkout", checkout)
        token = current_auth_principal.set(None)
        budgets = {}
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                for count in (1, 25):
                    async with db.async_session_factory() as session:
                        await session.execute(
                            text(
                                f"UPDATE {tables[kind]} SET archived_at = CASE WHEN id = "
                                "ANY(CAST(:ids AS uuid[])) THEN NULL ELSE now() END "
                                "WHERE id = ANY(CAST(:owned_ids AS uuid[]))"
                            ),
                            {
                                "ids": [str(id_) for id_ in resource_ids[:count]],
                                "owned_ids": [str(id_) for id_ in resource_ids],
                            },
                        )
                        await session.commit()
                    routes = [f"/api/v1/{paths[kind]}", f"/api/v1/{paths[kind]}/{resource_ids[0]}"]
                    if kind != "knowledge_base":
                        assigned_kind = "skills" if kind == "skill" else "artifact-types"
                        routes.append(f"/api/v1/agents/{public_ids[0]}/{assigned_kind}")
                    for path in routes:
                        warmed = await client.get(path)
                        assert warmed.status_code == 200, warmed.text
                        statements.clear()
                        leases.clear()
                        response = await client.get(path)
                        assert response.status_code == 200, response.text
                        payload = response.json()
                        returned = payload if isinstance(payload, list) else [payload]
                        is_global_list = path == f"/api/v1/{paths[kind]}"
                        rows = [row for row in returned if row["id"] in index_by_id] if is_global_list else returned
                        expected_ids = (
                            {str(id_) for id_ in resource_ids[:count]}
                            if isinstance(payload, list)
                            else {str(resource_ids[0])}
                        )
                        assert {row["id"] for row in rows} == expected_ids
                        for row in rows:
                            index = index_by_id[row["id"]]
                            expected = public_names + ([private_names[index]] if caller == "admin" else [])
                            assert _agent_names(row) == sorted(expected), (path, caller, row["agents"])
                        assert len([sql for sql in statements if " j JOIN agents a " in sql]) == 1
                        assert all(sql.lstrip().upper().startswith(("SELECT", "WITH")) for sql in statements), (
                            statements
                        )
                        measured = (len(statements), len(leases))
                        if count == 1:
                            budgets[path] = measured
                        else:
                            assert measured == budgets[path], (path, budgets[path], measured)
                        assert engine.pool.checkedout() == 0
                if caller == "admin":
                    # Permission decisions cannot survive an identity/role change,
                    # even when the resource and agent names stay exactly the same.
                    principal = principal.model_copy(update={"token_scopes": ()})
                    downgraded = await client.get(f"/api/v1/{paths[kind]}")
                    assert downgraded.status_code == 200
                    downgraded_rows = [row for row in downgraded.json() if row["id"] in index_by_id]
                    assert len(downgraded_rows) == 25
                    assert all(_agent_names(row) == sorted(public_names) for row in downgraded_rows)
                    principal = principal.model_copy(update={"token_scopes": ("agentflow:admin",)})
                    restored = await client.get(f"/api/v1/{paths[kind]}")
                    assert restored.status_code == 200
                    assert all(
                        _agent_names(row) == sorted([*public_names, private_names[index_by_id[row["id"]]]])
                        for row in restored.json()
                        if row["id"] in index_by_id
                    )
        finally:
            current_auth_principal.reset(token)
            event.remove(engine, "before_cursor_execute", query)
            event.remove(engine, "checkout", checkout)
    finally:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                delete(assignments[kind]).where(getattr(assignments[kind], columns[kind]).in_(resource_ids))
            )
            await session.execute(delete(models[kind]).where(models[kind].id.in_(resource_ids)))
            await session.execute(delete(Agent).where(Agent.id.in_([*public_ids, *private_ids])))
            assert await unrelated_flags(session) == original_flags
