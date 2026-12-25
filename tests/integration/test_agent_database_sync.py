"""Integration tests for agent database synchronization.

Verifies the system agents declared in `agents/` are mirrored into the
database with their stable decorator-supplied IDs.
"""

import dataclasses
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text

from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.connection import (
    _tenant_database_registry,
    get_current_tenant,
    get_database,
    tenant_context,
)
from agentflow_core.database.tenant_provisioning import TenantProvisioner

pytestmark = pytest.mark.usefixtures("platform_credentials")

EXPECTED_CORE_AGENTS = {
    "ResourceAuthorAgent": "3795144a-9d91-47b2-a5f0-928f82a9fd21",
    "MainAgent": "314c9222-262c-4110-822f-f81e34b7859f",
    "ResearchAgent": "3f26857d-3c31-46ee-aabb-c48cc1738f95",
    "ModelCouncilAgent": "c0dec0de-dead-beef-cafe-5ed1c0de0001",
    "EvaluationJudgeAgent": "e1a1f5f0-7f30-4d2b-8fc6-2b8c8e0d1b2a",
    "SlackAgent": "67029aec-da5c-4895-8855-0bb6a725c503",
    "DefaultSubAgent": "bb51bde8-27ee-42fe-bf31-477315067b8f",
    "EvalImproverAgent": "7c07bebd-a1d8-4b35-8a93-f6a930e854df",
}
EXTENSION_OWNED_AGENTS = {"RecordsAgent", "TasksAgent"}


@pytest_asyncio.fixture
async def isolated_catalog_tenant(monkeypatch):
    """Full catalog bootstrap must not seed the session-shared processing tenant."""
    tenant = f"catalog-bootstrap-{uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    created = False
    try:
        created = await provisioner.create_database(tenant)
        assert created
        await provisioner.run_migrations(tenant)
        monkeypatch.setenv("TENANT", tenant)
        async with tenant_context(tenant):
            db = await get_database()
            async with db.async_session_factory() as session:
                actual_database = await session.scalar(text("SELECT current_database()"))
            if actual_database != tenant:
                raise RuntimeError(
                    f"Refusing catalog bootstrap write: expected {tenant!r}, connected to {actual_database!r}"
                )
            from agentflow_core.bootstrap.tenant_tools import create_tenant_tool_state
            from agentflow_core.tools.discovery import import_tool_modules

            import_tool_modules()
            await create_tenant_tool_state().sync_system_tools_to_db(db)
            yield tenant
    finally:
        if created:
            entry = _tenant_database_registry.detach_for_testing(tenant)
            if entry is not None:
                await entry.close()
            cleanup = await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
            assert cleanup.database_dropped


@pytest.mark.integration
@pytest.mark.database
class TestAgentDatabaseSync:
    """Test suite for agent database synchronization."""

    @pytest.mark.asyncio
    async def test_system_agent_catalog_and_lookup_contract(self, isolated_catalog_tenant):
        """Verify the exact core catalog and both persisted lookup paths."""
        db = await get_database()
        assert db is not None, "Database should be configured"
        from agentflow_core.bootstrap.tenant_bootstrap import _upsert_system_agents
        from agentflow_core.bundled.agents import register_agent_implementations

        register_agent_implementations()
        await _upsert_system_agents(db)

        agents = await AgentCatalogStore(db).list_agents(limit=None)
        system_agent_ids = {agent.name: agent.id for agent in agents if agent.is_system_agent}
        assert system_agent_ids == EXPECTED_CORE_AGENTS

        for name, expected_id in EXPECTED_CORE_AGENTS.items():
            by_name = await AgentDefinitionStore(db).get_agent_by_name(name)
            by_id = await AgentDefinitionStore(db).get_agent(expected_id)
            assert by_name is not None, f"System agent '{name}' is missing from name lookup"
            assert by_id is not None, f"System agent '{name}' is missing from ID lookup"
            assert (by_name.name, by_name.id, by_name.is_system_agent) == (name, expected_id, True)
            assert (by_id.name, by_id.id, by_id.is_system_agent) == (name, expected_id, True)

    @pytest.mark.asyncio
    async def test_author_history_and_resource_opt_outs_survive_bootstrap(self, isolated_catalog_tenant):
        """An older composition preserves absent system agents, history, and grant choices."""
        from agentflow_core.artifacts.defaults import artifact_id_for
        from agentflow_core.bootstrap.tenant_bootstrap import (
            _sync_resource_catalog,
            bootstrap_tenant,
        )
        from agentflow_core.bundled.agents import register_agent_implementations
        from agentflow_core.skills.defaults import skill_id_for

        db = await get_database()
        register_agent_implementations()
        author_id = "3795144a-9d91-47b2-a5f0-928f82a9fd21"
        conversation_id, part_id = str(uuid4()), str(uuid4())
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                text("INSERT INTO agents(id,name,is_system_agent) VALUES(:id,'ResourceAuthorAgent',true)"),
                {"id": author_id},
            )
            await session.execute(
                text(
                    "INSERT INTO conversations(id,agent_id,title, origin_type) "
                    "VALUES(:id,:agent,'Existing draft review', 'user_chat')"
                ),
                {"id": conversation_id, "agent": author_id},
            )
            await session.execute(
                text(
                    "INSERT INTO conversation_parts(id,conversation_id,seq,part_type,content) "
                    "VALUES(:id,:conversation,1,'agent_text','Preserved draft conversation')"
                ),
                {"id": part_id, "conversation": conversation_id},
            )
        for _ in range(2):
            await bootstrap_tenant(db)
            assert (await AgentDefinitionStore(db).get_agent_by_name("ResourceAuthorAgent")).id == author_id
        async with db.async_session_factory() as session:
            history = (
                await session.execute(
                    text(
                        "SELECT c.agent_id,c.title,p.content FROM conversations c "
                        "JOIN conversation_parts p ON p.conversation_id=c.id WHERE c.id=:id AND p.id=:part"
                    ),
                    {"id": conversation_id, "part": part_id},
                )
            ).one()
            assert tuple(history) == (author_id, "Existing draft review", "Preserved draft conversation")
            for table, column, ids in (
                (
                    "agent_skills",
                    "skill_id",
                    [skill_id_for(name) for name in ("skill-authoring", "tool-authoring", "artifact-authoring")],
                ),
                (
                    "agent_artifacts",
                    "artifact_id",
                    [artifact_id_for(name) for name in ("draft_skill", "draft_tool", "draft_artifact_renderer")],
                ),
            ):
                active = (
                    (
                        await session.execute(
                            text(f"SELECT {column}::text FROM {table} WHERE agent_id=:agent AND archived_at IS NULL"),
                            {"agent": EXPECTED_CORE_AGENTS["ResourceAuthorAgent"]},
                        )
                    )
                    .scalars()
                    .all()
                )
                assert set(ids) <= set(active)
                await session.execute(
                    text(
                        f"UPDATE {table} SET archived_at = now() WHERE agent_id=:agent AND {column}=CAST(:id AS uuid)"
                    ),
                    {"agent": EXPECTED_CORE_AGENTS["ResourceAuthorAgent"], "id": ids[0]},
                )
            await session.commit()
        visual_names = {
            "table",
            "metric",
            "chart",
            "sparkline",
            "timeline",
            "map",
            "quiz",
            "kpi_card",
            "word_cloud",
            "youtube_video",
        }
        async with db.async_session_factory() as session, session.begin():
            actual = (
                await session.execute(
                    text(
                        "SELECT a.name,a.display_mode,(aa.archived_at IS NULL) AS is_active FROM artifacts a "
                        "JOIN agent_artifacts aa ON aa.artifact_id=a.id WHERE aa.agent_id=:agent AND "
                        "a.name=ANY(:names)"
                    ),
                    {"agent": EXPECTED_CORE_AGENTS["MainAgent"], "names": sorted(visual_names)},
                )
            ).all()
            assert {row.name for row in actual} == visual_names
            assert {(row.display_mode, row.is_active) for row in actual} == {("inline", True)}
            await session.execute(
                text("UPDATE agent_artifacts SET archived_at = now() WHERE agent_id=:agent AND artifact_id=:artifact"),
                {"agent": EXPECTED_CORE_AGENTS["MainAgent"], "artifact": artifact_id_for("chart")},
            )
        for _ in range(2):
            await _sync_resource_catalog(db, get_current_tenant())
        async with db.async_session_factory() as session:
            assert (
                await session.execute(
                    text(
                        "SELECT (archived_at IS NULL) AS is_active FROM agent_artifacts WHERE "
                        "agent_id=:agent AND artifact_id=:artifact"
                    ),
                    {"agent": EXPECTED_CORE_AGENTS["MainAgent"], "artifact": artifact_id_for("chart")},
                )
            ).scalar_one() is False
            assert (
                await session.execute(
                    text("SELECT count(*) FROM artifacts WHERE name=ANY(:names)"), {"names": sorted(visual_names)}
                )
            ).scalar_one() == 10
            for table, column, ident in (
                ("agent_skills", "skill_id", skill_id_for("skill-authoring")),
                ("agent_artifacts", "artifact_id", artifact_id_for("draft_skill")),
            ):
                assert (
                    await session.execute(
                        text(
                            f"SELECT (archived_at IS NULL) AS is_active FROM {table} WHERE "
                            f"agent_id=:agent AND {column}=CAST(:id AS uuid)"
                        ),
                        {"agent": EXPECTED_CORE_AGENTS["ResourceAuthorAgent"], "id": ident},
                    )
                ).scalar_one() is False
        agents = await AgentCatalogStore(db).list_agents(limit=None, active_only=False)

        seeded_extension_agents = EXTENSION_OWNED_AGENTS & {agent.name for agent in agents}
        assert seeded_extension_agents == set()


@pytest.mark.integration
@pytest.mark.database
@pytest.mark.asyncio
async def test_relationship_exclusion_converges_without_removing_other_parents(isolated_catalog_tenant, monkeypatch):
    """The installation removes one existing edge, not Research or other owners' choices."""
    from agentflow_core.agents.agent_factory import AgentFactory
    from agentflow_core.agents.sub_agent import SubAgent
    from agentflow_core.bootstrap.tenant_bootstrap import _sync_relationships, _sync_sub_agent_counts
    from agentflow_core.catalog.agent_relationship_authority_service import get_active_sub_agent_relationships
    from agentflow_core.extensions import register_agent_relationship_defaults
    from agentflow_core.extensions.contributions import extension_contribution_registry

    class Root:
        pass

    class Research(SubAgent):
        _sub_agent_definition = dataclasses.replace(SubAgent._sub_agent_definition, parents=("MainAgent",))

    names = (
        "MainAgent",
        "ResearchAgent",
        "RecordsAgent",
        "OpportunityAgent",
        "DormantAgent",
        "CustomParent",
        "CustomChild",
    )
    ids = {name: str(uuid4()) for name in names}
    implementations = {name: Research if name == "ResearchAgent" else Root for name in names[:5]}
    monkeypatch.setattr(AgentFactory, "list_implementations", lambda: implementations)
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        for name in names:
            await session.execute(
                text(
                    "INSERT INTO agents(id,name,is_system_agent,archived_at) "
                    "VALUES(:id,:name,:system,CASE WHEN :active THEN NULL ELSE now() END)"
                ),
                {
                    "id": ids[name],
                    "name": name,
                    "system": not name.startswith("Custom"),
                    "active": name != "DormantAgent",
                },
            )
        for parent, child, active in (
            ("MainAgent", "ResearchAgent", True),
            ("RecordsAgent", "ResearchAgent", False),
            ("OpportunityAgent", "ResearchAgent", True),
            ("CustomParent", "ResearchAgent", True),
            ("MainAgent", "CustomChild", True),
        ):
            await session.execute(
                text(
                    "INSERT INTO agent_subagents(parent_id,child_id,archived_at) "
                    "VALUES(:parent,:child,CASE WHEN :active THEN NULL ELSE now() END)"
                ),
                {"parent": ids[parent], "child": ids[child], "active": active},
            )

    async def persisted_edges():
        async with db.async_session_factory() as session:
            return {
                (row.parent_id, row.child_id): row.is_active
                for row in await session.execute(
                    text(
                        "SELECT parent_id,child_id,(archived_at IS NULL) AS is_active FROM "
                        "agent_subagents WHERE parent_id=ANY(:ids)"
                    ),
                    {"ids": list(ids.values())},
                )
            }

    before = await persisted_edges()
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_agent_relationship_defaults(
            "MainAgent", (), excluded_child_agent_names=("ResearchAgent", "DormantAgent")
        )
        register_agent_relationship_defaults("RecordsAgent", {"ResearchAgent"})
        register_agent_relationship_defaults("OpportunityAgent", {"ResearchAgent"})
        extension_contribution_registry.validate_agent_relationship_defaults(registered_agent_names=implementations)
        for _ in range(2):
            await _sync_relationships(db)
            await _sync_sub_agent_counts(db)
            assert await persisted_edges() == {
                edge: value for edge, value in before.items() if edge != (ids["MainAgent"], ids["ResearchAgent"])
            }
        active = await get_active_sub_agent_relationships(
            db, [ids[name] for name in ("MainAgent", "RecordsAgent", "OpportunityAgent", "CustomParent")]
        )
        assert {parent: tuple(child.child_id for child in children) for parent, children in active.items()} == {
            ids["MainAgent"]: (ids["CustomChild"],),
            ids["RecordsAgent"]: (),
            ids["OpportunityAgent"]: (ids["ResearchAgent"],),
            ids["CustomParent"]: (ids["ResearchAgent"],),
        }
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(text("SELECT count(*) FROM agents WHERE id=:id"), {"id": ids["ResearchAgent"]})
                == 1
            )
            assert (
                await session.scalar(text("SELECT sub_agent_count FROM agents WHERE id=:id"), {"id": ids["MainAgent"]})
                == 1
            )
            assert (
                await session.scalar(
                    text("SELECT sub_agent_count FROM agents WHERE id=:id"), {"id": ids["RecordsAgent"]}
                )
                == 0
            )
        extension_contribution_registry.restore(snapshot)
        register_agent_relationship_defaults("RecordsAgent", {"ResearchAgent"})
        register_agent_relationship_defaults("OpportunityAgent", {"ResearchAgent"})
        await _sync_relationships(db)
        restored = await persisted_edges()
        assert restored[(ids["MainAgent"], ids["ResearchAgent"])] is True
        assert {
            edge: value for edge, value in restored.items() if edge != (ids["MainAgent"], ids["ResearchAgent"])
        } == {edge: value for edge, value in before.items() if edge != (ids["MainAgent"], ids["ResearchAgent"])}
    finally:
        extension_contribution_registry.restore(snapshot)
