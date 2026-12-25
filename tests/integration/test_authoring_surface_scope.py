"""Managed authoring defaults cost no ordinary-chat catalog tokens; explicit grants remain authoritative."""

import importlib
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import text

from agentflow_core.agent_catalog import shared_registry
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.app.endpoints.agents import list_agents
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.context.tool_context import (
    get_runtime_resources,
    set_auth_principal,
    set_runtime_resources,
)
from agentflow_core.database.agent_assignment_store import AgentAssignmentStore
from agentflow_core.database.connection import get_database
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.runtime_resources.composition import runtime_resource_catalog
from agentflow_core.skills.defaults import skill_id_for
from tests.fixtures.agent_assignments import update_agent_configuration
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("platform_credentials")]

AUTHORING = {
    "skills_settings": ("skill-authoring", "draft_skill"),
    "tools_settings": ("tool-authoring", "draft_tool"),
    "artifacts_settings": ("artifact-authoring", "draft_artifact_renderer"),
}
SKILLS = {pair[0] for pair in AUTHORING.values()}
ARTIFACTS = {pair[1] for pair in AUTHORING.values()}


async def test_authoring_catalog_is_owned_by_the_child_not_navigation(processing_tenant, monkeypatch):
    db = await get_database()
    await bootstrap_tenant(db)
    main = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
    author = await AgentDefinitionStore(db).get_agent_by_name("ResourceAuthorAgent")
    principal = authenticated_principal_fixture(
        user_id="auth0|author", tenant_name=processing_tenant, token_scopes=("agentflow:admin",)
    )
    set_auth_principal(principal)
    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", DatabaseBackedRegistry(cache_enabled=False))
    visible = await list_agents(principal)
    root = next(agent for agent in visible if agent.name == "ResourceAuthorAgent")
    assert root.id == author.id and root.source == "system" and root.available and root.can_be_chat_root
    specialists = SKILLS | {"agent-authoring", "guardrail-authoring", "knowledge-base-authoring", "prompt-authoring"}
    for row, expected in ((main, set()), (author, specialists)):
        agent = await AgentFactory.create_from_db(row.id)
        before = (
            await AgentAssignmentStore(db).get_skills(row.id),
            await AgentAssignmentStore(db).get_artifacts(row.id),
        )
        for surface in (None, *AUTHORING):
            await agent.bind_runtime_artifact_types(
                RuntimeContext(memory_enabled=False, origin_type="user_chat", origin_surface=surface)
            )
            bound = get_runtime_resources()
            assert specialists.intersection(s.name for s in bound.skills) == expected
        assert (
            await AgentAssignmentStore(db).get_skills(row.id),
            await AgentAssignmentStore(db).get_artifacts(row.id),
        ) == before
    set_runtime_resources(None)
    set_auth_principal(None)


async def test_explicit_same_value_selection_and_upsert_remain_user_owned_after_bootstrap(processing_tenant):
    db = await get_database()
    await bootstrap_tenant(db)
    main = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
    chosen = skill_id_for("skill-authoring")
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(
                text("SELECT assignment_source FROM agent_skills WHERE agent_id=:id AND skill_id=CAST(:skill AS uuid)"),
                {"id": main.id, "skill": chosen},
            )
            is None
        )
    await AgentCatalogStore(db).assign_skill(main.id, chosen)
    await AgentCatalogStore(db).assign_skill(main.id, skill_id_for("artifact-authoring"))
    bulk_chosen = skill_id_for("tool-authoring")
    async with db.async_session_factory() as session, session.begin():
        await AgentCatalogStore(db).assign_skill_to_agents([main.id], bulk_chosen, session=session)
    await bootstrap_tenant(db)
    async with db.async_session_factory() as session:
        assert (
            await session.execute(
                text(
                    "SELECT skill_id::text,assignment_source FROM agent_skills "
                    "WHERE agent_id=:id AND skill_id=ANY(CAST(:ids AS uuid[])) ORDER BY skill_id::text"
                ),
                {"id": main.id, "ids": [chosen, bulk_chosen]},
            )
        ).all() == sorted([(chosen, "user"), (bulk_chosen, "user")])
    current_skills = await AgentAssignmentStore(db).get_skills(main.id)
    current_artifacts = await AgentAssignmentStore(db).get_artifacts(main.id)
    async with db.async_session_factory() as session, session.begin():
        await AgentCatalogStore(db).replace_agent_assignments_in_session(
            session, main.id, skill_ids=current_skills, artifact_ids=current_artifacts
        )
    await update_agent_configuration(db, main.id, {}, skill_ids=current_skills, artifact_ids=current_artifacts)
    await bootstrap_tenant(db)
    async with db.async_session_factory() as session:
        for table in ("agent_skills", "agent_artifacts"):
            assert (
                await session.execute(
                    text(f"SELECT DISTINCT assignment_source FROM {table} WHERE agent_id=:id AND archived_at IS NULL"),
                    {"id": main.id},
                )
            ).scalars().all() == ["user"]
    catalog = await runtime_resource_catalog(db=db, agent_id=main.id)
    assert {s.name for s in catalog.skills} >= SKILLS
    assert {a.name for a in catalog.artifacts} >= ARTIFACTS
    assert (
        await AgentAssignmentStore(db).get_skills(main.id),
        await AgentAssignmentStore(db).get_artifacts(main.id),
    ) == (current_skills, current_artifacts)


async def test_populated_0425_keeps_unknown_and_old_writer_intent_user_owned(processing_tenant, monkeypatch):
    db = await get_database()
    migration = importlib.import_module("agentflow_core.migrations.versions.0425_authoring_assignment_provenance")
    async with db.engine.begin() as connection:
        await connection.execute(
            text("CREATE TEMP TABLE agent_skills(agent_id text,skill_id uuid,is_active boolean) ON COMMIT DROP")
        )
        await connection.execute(
            text("INSERT INTO agent_skills VALUES('old',:id,true),('opted-out',:id,false)"), {"id": uuid4()}
        )

        def upgrade(sync):
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(sync)))
            migration.upgrade()

        await connection.run_sync(upgrade)
        await connection.execute(
            text("INSERT INTO agent_skills(agent_id,skill_id,is_active) VALUES('old-writer',:id,true)"), {"id": uuid4()}
        )
        rows = (
            await connection.execute(
                text("SELECT agent_id,is_active,assignment_source FROM agent_skills ORDER BY agent_id")
            )
        ).all()
        assert rows == [("old", True, "user"), ("old-writer", True, "user"), ("opted-out", False, "user")]


async def test_populated_author_cutover_preserves_user_grants_and_old_history(
    _legacy_lifecycle_database, processing_tenant, monkeypatch
):
    from agentflow_core.conversation_management.conversation_service import ConversationService
    from agentflow_core.database.migration_models import Agent

    db = await get_database()
    await bootstrap_tenant(db)
    main = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
    legacy_id = "5b1f3a7c-9d2e-4e62-9a31-7f7b9d4a1c20"
    async with db.async_session_factory() as session, session.begin():
        session.add(Agent(id=legacy_id, name="ArtifactAuthorAgent", is_system_agent=True))
        for name, source in (("skill-authoring", "system_default"), ("tool-authoring", "user")):
            await session.execute(
                text("""INSERT INTO agent_skills(agent_id,skill_id,is_active,assignment_source)
                VALUES(:agent,CAST(:skill AS uuid),true,:source)"""),
                {"agent": main.id, "skill": skill_id_for(name), "source": source},
            )
    conversation = await ConversationService.create_conversation(owner_user_id="old-author", agent_id=legacy_id)
    migration = importlib.import_module("agentflow_core.migrations.versions.0453_resource_author")
    async with db.engine.begin() as connection:

        def upgrade(sync):
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(sync)))
            migration.upgrade()

        await connection.run_sync(upgrade)
    await bootstrap_tenant(db)
    async with db.async_session_factory() as session:
        rows = (
            await session.execute(
                text("""SELECT s.name,a.is_active,a.assignment_source
            FROM agent_skills a JOIN skills s ON s.id=a.skill_id
            WHERE a.agent_id=:id AND s.name IN ('skill-authoring','tool-authoring') ORDER BY s.name"""),
                {"id": main.id},
            )
        ).all()
        assert rows == [("skill-authoring", False, "system_default"), ("tool-authoring", True, "user")]
        assert (
            await session.execute(text("SELECT is_active FROM agents WHERE id=:id"), {"id": legacy_id})
        ).scalar_one() is False
        assert (
            await session.execute(text("SELECT agent_id FROM conversations WHERE id=:id"), {"id": conversation.id})
        ).scalar_one() == legacy_id
