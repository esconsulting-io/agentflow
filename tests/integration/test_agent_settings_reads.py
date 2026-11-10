"""Settings reads must not build executable graphs or depend on runtime tool availability."""

from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import Request
import pytest
from sqlalchemy import delete, event, text

from app.api_errors import ApiError
from app.endpoints import (
    agents,
    artifact_types,
    guardrails as guardrail_endpoints,
    knowledge_bases_catalog,
    prompts,
    skills,
)
from app.endpoints.agent_assignment_routes import load_assignment_agent
from framework.agents.agent_factory import AgentFactory
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.bootstrap.tenant_bootstrap import _sync_guardrail_catalog
from framework.database.connection import get_current_tenant, get_database
from framework.database.migration_models import (
    Agent,
    AgentArtifacts,
    AgentKnowledgeBases,
    AgentSkills,
    AgentSubagents,
    ArtifactModel,
    KnowledgeBaseModel,
    PromptConfig,
    SkillFile,
    SkillModel,
)
from framework.services.agent_catalog_service import agent_metadata_read_session
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def _agent_skills(agent_id, user):
    """The ``GET /agents/{agent_id}/skills`` read path: one session for the agent and its skills."""
    async with agent_metadata_read_session(await get_database(), agent_id=agent_id) as session:
        agent = await load_assignment_agent(agent_id, user, session=session)
        return await skills._list_agent_skills(agent, user, False, session)


async def _agent_guardrails(agent_id, user):
    """The ``GET /agents/{agent_id}/guardrails`` read path: one session for the agent and its guardrails."""
    async with agent_metadata_read_session(await get_database(), agent_id=agent_id) as session:
        agent = await load_assignment_agent(agent_id, user, session=session)
        return await guardrail_endpoints._list_agent_guardrails(agent, user, False, session)


async def _agent_knowledge_bases(agent_id, user):
    """The ``GET /agents/{agent_id}/knowledge-bases`` read path: one session for the agent and its KBs."""
    async with agent_metadata_read_session(await get_database(), agent_id=agent_id) as session:
        agent = await load_assignment_agent(agent_id, user, session=session)
        return await knowledge_bases_catalog._list_agent_knowledge_bases(
            agent, user, False, session, request=Request({"type": "http", "headers": []})
        )


async def _agent_artifact_types(agent_id, user):
    """The ``GET /agents/{agent_id}/artifact-types`` read path: one session for the agent and its types."""
    async with agent_metadata_read_session(await get_database(), agent_id=agent_id) as session:
        agent = await load_assignment_agent(agent_id, user, session=session)
        return await artifact_types._list_agent_artifact_types(agent, user, False, session)


@pytest.fixture
async def settings_rows(processing_tenant, size):
    """Own generated IDs before setup writes, including when setup or assertions fail."""
    db = await get_database()
    ids = [str(uuid4()) for _ in range(size)]
    resource_ids = [uuid4() for _ in range(size)]
    try:
        yield db, ids, resource_ids
    finally:
        async with db.async_session_factory() as session:
            # Agent deletion cascades to assignments, sub-agent edges and prompt
            # config; skill deletion also removes its files. Keep shared catalog
            # definitions and every row owned by other tests intact.
            for model, owned_ids in (
                (Agent, ids),
                (KnowledgeBaseModel, resource_ids),
                (ArtifactModel, resource_ids),
                (SkillModel, resource_ids),
            ):
                await session.execute(delete(model).where(model.id.in_(owned_ids)))
            await session.commit()


@pytest.mark.parametrize("size", [1, 50])
async def test_settings_reads_are_independent_of_execution_graph(settings_rows, monkeypatch, size):
    db, ids, resource_ids = settings_rows
    user = authenticated_principal_fixture(
        user_id="settings-reader",
        tenant_name=get_current_tenant(),
        token_scopes=("agentflow:admin",),
    )
    async with db.async_session_factory() as session:
        session.add_all(
            [
                Agent(id=id, name=f"SettingsRead{ids[0][:8]}{i}", is_system_agent=False, retrieval_mode="tool_calls")
                for i, id in enumerate(ids)
            ]
        )
        session.add_all(
            [
                SkillModel(id=id, name=f"settings-skill-{ids[0][:8]}-{i}", description="Assigned", is_system_skill=True)
                for i, id in enumerate(resource_ids)
            ]
        )
        session.add_all(
            [
                ArtifactModel(
                    id=id, name=f"settings_artifact_{ids[0][:8]}_{i}", label="Fixture", description="Assigned"
                )
                for i, id in enumerate(resource_ids)
            ]
        )
        session.add_all(
            [
                KnowledgeBaseModel(id=id, name=f"settings-kb-{ids[0][:8]}-{i}", config={}, is_public=True)
                for i, id in enumerate(resource_ids)
            ]
        )
        await session.flush()
        session.add(PromptConfig(agent_id=ids[0], block_ids=[]))
        session.add_all([AgentSubagents(parent_id=ids[0], child_id=id) for id in ids[1:]])
        session.add_all([AgentSkills(agent_id=ids[0], skill_id=id) for id in resource_ids])
        session.add_all([AgentArtifacts(agent_id=ids[0], artifact_id=id) for id in resource_ids])
        session.add_all([AgentKnowledgeBases(agent_id=ids[0], knowledge_base_id=id) for id in resource_ids])
        session.add_all([SkillFile(skill_id=id, path="references/guide.md", content="guide") for id in resource_ids])
        await session.commit()
    await _sync_guardrail_catalog(db)
    from framework.guardrails.definitions import load_guardrail_definitions

    definition = load_guardrail_definitions()[0]
    async with db.async_session_factory() as session:
        await db.assign_guardrails_if_absent_in_session(session, [ids[0]], [definition.id])
        await session.commit()

    async def forbidden(*args, **kwargs):
        raise AssertionError("A settings read constructed an execution graph")

    monkeypatch.setattr(AgentFactory, "create_from_db", forbidden)
    monkeypatch.setattr(prompts, "get_agent_by_id", forbidden)
    registry = DatabaseBackedRegistry(cache_enabled=False)
    monkeypatch.setattr(registry, "ensure_tenant_ready", AsyncMock())
    monkeypatch.setattr(agents, "get_agent_registry", lambda: registry)
    # The fixture owns its root agent; the catalog's required-root check targets it.
    from framework.services import agent_catalog_service

    monkeypatch.setattr(agent_catalog_service, "MAIN_AGENT_NAME", f"SettingsRead{ids[0][:8]}0")
    engine = db.engine.sync_engine
    sql, leases = [], []

    def query(_connection, _cursor, statement, *_args):
        sql.append(statement)

    def checkout(*_args):
        leases.append(1)

    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    try:

        async def measure(call, max_sql, max_leases):
            sql.clear()
            leases.clear()
            result = await call()
            assert len(sql) <= max_sql
            assert len(leases) <= max_leases
            assert all(
                statement.lstrip().upper().startswith(("SELECT", "WITH CATALOG AS MATERIALIZED")) for statement in sql
            )
            assert all("system_catalog_state" not in statement for statement in sql)
            assert engine.pool.checkedout() == 0
            return result

        # The agent row on its own lease, then the catalog projection on one more.
        info = await measure(lambda: agents.get_agent(ids[0], user), 6, 2)
        assert info.id == ids[0] and info.name == f"SettingsRead{ids[0][:8]}0"
        assert info.tool_count == 0 and info.sub_agent_count == size - 1
        assert info.retrieval_mode == "tool_calls"
        assert info.skill_count == info.knowledge_base_count == len(resource_ids)

        if size > 1:

            async def available_child(child_name, *, parent_agent_name):
                assert parent_agent_name == info.name
                assert engine.pool.checkedout() == 0
                return child_name != f"SettingsRead{ids[0][:8]}{size - 1}"

            from framework.services import agent_catalog_service

            with monkeypatch.context() as gating:
                gating.setattr(agent_catalog_service, "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True)
                gating.setattr(agent_catalog_service, "agent_available_for_integrations", available_child)
                gated = await agents.get_agent(ids[0], user)
                assert gated.sub_agent_count == size - 2

        artifacts = await measure(lambda: _agent_artifact_types(ids[0], user), 5, 1)
        assert {item.id for item in artifacts} == {str(id) for id in resource_ids}
        assigned_skills = await measure(lambda: _agent_skills(ids[0], user), 5, 1)
        assert {item.id for item in assigned_skills} == {str(id) for id in resource_ids}
        # Agent, assigned KBs, catalog facts and agent refs; the refs read takes its own short lease.
        kbs = await measure(lambda: _agent_knowledge_bases(ids[0], user), 4, 2)
        assert {item.id for item in kbs} == {str(id) for id in resource_ids}
        guardrails = await measure(lambda: _agent_guardrails(ids[0], user), 5, 1)
        assert guardrails and all(item.assignment.instance_id for item in guardrails)
        blocks = await measure(lambda: prompts.get_prompt_blocks(id=ids[0], _current_user=user), 3, 2)
        config = await measure(lambda: prompts.get_prompt_configuration(id=ids[0], current_user=user), 4, 3)
        assert config.block_ids == [] and config.revision == 1
        assert config.catalog_revision == blocks.catalog_revision

        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE agent_skills SET is_active=false WHERE agent_id=:agent AND skill_id=:skill"),
                {"agent": ids[0], "skill": resource_ids[-1]},
            )
            await session.commit()
        remaining = await _agent_skills(ids[0], user)
        assert {item.id for item in remaining} == {str(id) for id in resource_ids[:-1]}
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE agents SET is_active=false WHERE id=:id"), {"id": ids[0]})
            await session.commit()
        with pytest.raises(ApiError) as error:
            await _agent_skills(ids[0], user)
        assert (error.value.status_code, error.value.body.code) == (404, "agent_not_found")
        with pytest.raises(ApiError) as detail_error:
            await agents.get_agent(ids[0], user)
        assert (detail_error.value.status_code, detail_error.value.body.code) == (404, "agent_not_found")
        assert engine.pool.checkedout() == 0
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)
