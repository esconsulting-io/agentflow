"""Managed authoring defaults cost no ordinary-chat catalog tokens; explicit grants remain authoritative."""

import importlib
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import text

from app.endpoints import manifests
from framework.agents.agent_factory import AgentFactory
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.context.tool_context import (
    get_runtime_resources,
    set_agent_id,
    set_artifacts,
    set_auth_principal,
    set_runtime_resources,
    set_skills,
    set_tools,
)
from framework.database.connection import get_database
from framework.exceptions import ToolError
from framework.execution.runtime_context import RuntimeContext
from framework.prompts.resource_catalogs import render_artifact_catalog, render_skill_catalog
from framework.services.runtime_resource_catalog import runtime_resource_catalog
from framework.skills.defaults import skill_id_for
from tests.fixtures.principals import authenticated_principal_fixture
from tools.internal.load_artifact_spec import load_artifact_spec
from tools.internal.load_skill import load_skill

pytestmark = [pytest.mark.integration, pytest.mark.database]

AUTHORING = {
    "skills_settings": ("skill-authoring", "draft_skill"),
    "tools_settings": ("tool-authoring", "draft_tool"),
    "artifacts_settings": ("artifact-authoring", "draft_artifact_renderer"),
}
SKILLS = {pair[0] for pair in AUTHORING.values()}
ARTIFACTS = {pair[1] for pair in AUTHORING.values()}


async def test_managed_main_chat_and_settings_use_the_same_grants_with_different_catalogs(processing_tenant):
    db = await get_database()
    await bootstrap_tenant(db)
    principal = authenticated_principal_fixture(user_id="surface-author", tenant_name=processing_tenant)
    set_auth_principal(principal)
    main = await db.get_agent_by_name("MainAgent")
    agent = await AgentFactory.create_from_db(main.id)
    set_agent_id(main.id)
    set_skills(None)
    set_artifacts(None)
    try:
        before = (await db.get_skills(main.id), await db.get_artifacts(main.id))
        published_skills = await manifests.skills(db, main.id)
        published_artifacts = await manifests.artifacts(db, main.id)
        assert {row["name"] for row in published_skills} >= SKILLS
        assert {row["name"] for row in published_artifacts} >= ARTIFACTS
        full = await runtime_resource_catalog(db=db, agent_id=main.id)
        full_catalog = render_skill_catalog(full.skills) + render_artifact_catalog(full.artifacts)
        ordinary = RuntimeContext(memory_enabled=False, origin_type="user_chat", origin_surface="chat")
        await agent.bind_runtime_artifact_types(ordinary)
        set_tools(agent.resolve_selected_tool_names(None))
        resources = get_runtime_resources()
        assert not SKILLS.intersection(skill.name for skill in resources.skills)
        assert not ARTIFACTS.intersection(artifact.name for artifact in resources.artifacts)
        normal_catalog = render_skill_catalog(resources.skills) + render_artifact_catalog(resources.artifacts)
        assert len(normal_catalog) < len(full_catalog)
        with pytest.raises(ToolError) as missing:
            await load_skill("skill-authoring")
        assert missing.value.error_type == "SKILL_NOT_FOUND"
        for surface, (skill, artifact) in AUTHORING.items():
            context = RuntimeContext(memory_enabled=False, origin_type="embedded_chat", origin_surface=surface)
            restored = RuntimeContext.from_payload(context.to_payload())
            assert restored.origin_surface == surface
            await agent.bind_runtime_artifact_types(restored)
            set_tools(agent.resolve_selected_tool_names(None))
            bound = get_runtime_resources()
            assert SKILLS.intersection(s.name for s in bound.skills) == {skill}
            assert ARTIFACTS.intersection(a.name for a in bound.artifacts) == {artifact}
            async with db.async_session_factory() as session:
                body = await session.scalar(
                    text("SELECT body FROM skills WHERE name=:name AND is_system_skill"), {"name": skill}
                )
            assert (await load_skill(skill)).startswith(body)
            assert artifact in await load_artifact_spec(artifact)
        # Old clients may explicitly select resources without sending the new surface field.
        await agent.bind_runtime_artifact_types(
            RuntimeContext(memory_enabled=False, origin_type="user_chat", skills=[s.id for s in full.skills])
        )
        bound = get_runtime_resources()
        assert "tool-authoring" in {s.name for s in bound.skills} and "draft_tool" in {a.name for a in bound.artifacts}
        # Existing non-chat/direct producer calls keep their declared defaults.
        await agent.bind_runtime_artifact_types(RuntimeContext(memory_enabled=False))
        assert {s.name for s in get_runtime_resources().skills} >= SKILLS
        # The purpose-built authoring agent keeps its defaults without a Chat surface.
        author = await db.get_agent_by_name("ArtifactAuthorAgent")
        author_agent = await AgentFactory.create_from_db(author.id)
        await author_agent.bind_runtime_artifact_types(RuntimeContext(memory_enabled=False))
        assert "artifact-authoring" in {s.name for s in get_runtime_resources().skills}
        assert (await db.get_skills(main.id), await db.get_artifacts(main.id)) == before
    finally:
        set_runtime_resources(None)
        set_tools(None)
        set_skills(None)
        set_artifacts(None)
        set_agent_id(None)
        set_auth_principal(None)


async def test_explicit_same_value_selection_and_upsert_remain_user_owned_after_bootstrap(processing_tenant):
    db = await get_database()
    await bootstrap_tenant(db)
    main = await db.get_agent_by_name("MainAgent")
    chosen = skill_id_for("skill-authoring")
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(
                text("SELECT assignment_source FROM agent_skills WHERE agent_id=:id AND skill_id=CAST(:skill AS uuid)"),
                {"id": main.id, "skill": chosen},
            )
            == "system_default"
        )
    await db.assign_skill(main.id, chosen)
    bulk_chosen = skill_id_for("tool-authoring")
    async with db.async_session_factory() as session, session.begin():
        await db.assign_skill_to_agents([main.id], bulk_chosen, session=session)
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
    current_skills = await db.get_skills(main.id)
    current_artifacts = await db.get_artifacts(main.id)
    async with db.async_session_factory() as session, session.begin():
        await db.replace_agent_assignments_in_session(
            session, main.id, skill_ids=current_skills, artifact_ids=current_artifacts
        )
    await db.update_agent_configuration(main.id, {}, skill_ids=current_skills, artifact_ids=current_artifacts)
    await bootstrap_tenant(db)
    async with db.async_session_factory() as session:
        for table in ("agent_skills", "agent_artifacts"):
            assert (
                await session.execute(
                    text(f"SELECT DISTINCT assignment_source FROM {table} WHERE agent_id=:id AND is_active"),
                    {"id": main.id},
                )
            ).scalars().all() == ["user"]
    catalog = await runtime_resource_catalog(db=db, agent_id=main.id, agent_name="MainAgent")
    assert {s.name for s in catalog.skills} >= SKILLS
    assert {a.name for a in catalog.artifacts} >= ARTIFACTS
    assert (await db.get_skills(main.id), await db.get_artifacts(main.id)) == (current_skills, current_artifacts)


async def test_populated_0425_keeps_unknown_and_old_writer_intent_user_owned(processing_tenant, monkeypatch):
    db = await get_database()
    migration = importlib.import_module("migrations.versions.0425_authoring_assignment_provenance")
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
