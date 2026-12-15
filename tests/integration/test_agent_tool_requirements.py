"""Real PostgreSQL coverage for required grants, durable choices, and lifecycle cleanup."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from app.endpoints.tools import _assignment
from framework.agent_tool_requirements import (
    REQUIREMENT_CONFIG_KEY,
    USER_DISABLED_CONFIG_KEY,
    RequiredResourceError,
    RequiredToolError,
    get_agent_tool_requirements,
    preview_skill_tool_grants,
    sync_agent_tool_requirements,
)
from framework.agents.configuration_service import AgentConfigurationService
from framework.catalog.agent_definition_store import AgentDefinitionStore
from framework.catalog.agent_tool_assignment_service import AgentToolAuthorityError, require_active_agent_tools
from framework.catalog_authoring.agent_catalog_store import AgentCatalogStore, attach_agent_resource_with_required_tools
from framework.catalog_authoring.content_catalog_store import ContentCatalogStore
from framework.database.agent_assignment_store import AgentAssignmentStore
from framework.database.connection import parse_database_url
from framework.database.migration_models import Agent, ArtifactModel, SkillModel
from framework.database.postgresql import PostgreSQLSessionPool
from framework.tools.tool_service import ToolService
from tests.fixtures.agent_assignments import replace_agent_tools, update_agent_configuration
from tests.utils.catalog_writes import CatalogWrites
from tools.internal.planning import planning

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
async def state(monkeypatch):
    if not os.getenv("DATABASE_URL"):
        pytest.fail("Tool requirement integration tests require a migrated disposable DATABASE_URL")
    db = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await db.initialize()
    root, child = f"requirement-{uuid4()}", f"requirement-{uuid4()}"
    planning_skill_id = None
    names = [
        "get_current_time",
        "get_cached_result",
        "search_current_conversation",
        "search_past_conversations",
        "read_conversation",
        "search_attachments",
        "search_attachment_text",
        "read_attachment",
        "get_mention_context",
        planning.get().name,
        "list_mcp_resources",
        "read_mcp_resource",
        "message_agent",
        "get_agent_progress",
        "stop_agent",
        "message_parent",
        "retrieval",
        "read_kb_document",
        "load_skill",
        "load_artifact_spec",
        "read_artifact",
        "update_artifact",
        "search_web",
        "save_as_file",
        "create_artifact",
    ]
    async with db.async_session_factory() as session:
        if not await session.scalar(text("SELECT id FROM skills WHERE name = 'planning'")):
            planning_skill_id = str(uuid4())
            session.add(
                SkillModel(
                    id=planning_skill_id,
                    name="planning",
                    description="Plan playbook",
                    required_tools=["planning", "update_artifact"],
                )
            )
        for name in names:
            await session.execute(
                text("""
                INSERT INTO tools (id, name, description, source, available, is_public)
                VALUES (:id, :name, 'Requirement fixture', 'system', true, true)
                ON CONFLICT (name) DO UPDATE SET available = true, archived_at = NULL
            """),
                {"id": uuid4(), "name": name},
            )
        session.add_all(
            [Agent(id=root, name=root, is_system_agent=False), Agent(id=child, name=child, is_system_agent=False)]
        )
        await session.commit()

    async def database():
        return db

    monkeypatch.setattr("framework.agents.configuration_service.get_database", database)
    monkeypatch.setattr("framework.tools.tool_service.get_database", database)
    try:
        yield db, root, child
    finally:
        async with db.async_session_factory() as session:
            if planning_skill_id:
                await session.execute(
                    text("DELETE FROM skills WHERE id = CAST(:id AS uuid)"), {"id": planning_skill_id}
                )
            await session.execute(text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": [root, child]})
            await session.execute(text("DELETE FROM skills WHERE name = :name"), {"name": root})
            await session.execute(text("DELETE FROM knowledge_bases WHERE name = :name"), {"name": root})
            await session.execute(text("DELETE FROM artifacts WHERE name = :name"), {"name": root})
            await session.commit()
        await db.close()


async def assignments(db, agent_id):
    async with db.async_session_factory() as session:
        rows = await session.execute(
            text("""
            SELECT t.name, (at.archived_at IS NULL) AS is_active, at.assignment_source, at.config, at.updated_at
            FROM agent_tools at JOIN tools t ON t.id = at.tool_id WHERE at.agent_id = :id
        """),
            {"id": agent_id},
        )
        return {row.name: row for row in rows}


async def tool_id(db, name):
    async with db.async_session_factory() as session:
        return await session.scalar(text("SELECT id::text FROM tools WHERE name = :name"), {"name": name})


async def test_empty_creation_and_editor_echo_keep_recovery_required_and_managed(state):
    db, root, _ = state
    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(
            session, root, tool_ids=[], kb_ids=[], skill_ids=[], artifact_ids=[]
        )
        await session.commit()
    rows = await assignments(db, root)
    recovery = rows["get_cached_result"]
    assert recovery.is_active is True
    assert recovery.assignment_source == "system_default"
    assert recovery.config[REQUIREMENT_CONFIG_KEY] is True
    assert recovery.config["_required_by"] == ["Conversation history"]
    await require_active_agent_tools(db, root, ["get_cached_result"])
    assignment = _assignment("get_cached_result", recovery.config)
    assert assignment.required_by == ["Conversation history"]
    assert assignment.automatically_attached is True
    await replace_agent_tools(db, root, [await tool_id(db, "get_cached_result")])
    assert (await assignments(db, root))["get_cached_result"].config == recovery.config
    with pytest.raises(RequiredToolError, match="required for Conversation history"):
        await AgentCatalogStore(db).unassign_tool_from_agent(root, await tool_id(db, "get_cached_result"))


async def test_relationship_lifecycle_preserves_explicit_grants_and_restores_opt_outs(state):
    db, root, child = state
    await AgentCatalogStore(db).assign_tool_to_agent(root, await tool_id(db, "stop_agent"))
    await AgentCatalogStore(db).unassign_tool_from_agent(root, await tool_id(db, "message_agent"))
    await AgentConfigurationService.assign_sub_agent(root, child)
    rows = await assignments(db, root)
    assert rows["message_agent"].is_active is True
    assert rows["message_agent"].config[USER_DISABLED_CONFIG_KEY] is True
    assert rows["stop_agent"].assignment_source == "user"
    assert (await assignments(db, child))["message_parent"].is_active is True
    with pytest.raises(RequiredToolError, match="required by an agent"):
        await ToolService.set_tool_available(await tool_id(db, "get_agent_progress"), False)
    await AgentConfigurationService.unassign_sub_agent(root, child)
    rows = await assignments(db, root)
    assert rows["stop_agent"].is_active is True
    assert rows["stop_agent"].config == {}
    assert rows["message_agent"].is_active is False
    assert rows["message_agent"].assignment_source == "user"
    assert rows["message_agent"].config == {}
    assert "get_agent_progress" not in rows
    assert "message_parent" not in await assignments(db, child)
    await AgentConfigurationService.assign_sub_agent(root, child)
    await require_active_agent_tools(db, root, ["message_agent", "get_agent_progress", "stop_agent"])


async def test_shared_skill_and_kb_requirements_survive_until_the_last_owner(state):
    db, root, _ = state
    skill_id, kb_id = uuid4(), uuid4()
    async with db.async_session_factory() as session:
        session.add(
            SkillModel(id=skill_id, name=root, description="fixture", required_tools=["retrieval", "search_web"])
        )
        await session.execute(
            text("""
            INSERT INTO knowledge_bases (id, name, description, config, published_at)
            VALUES (:id, :name, 'Requirement fixture', '{}'::jsonb, now())
        """),
            {"id": kb_id, "name": root},
        )
        await session.commit()
    await AgentCatalogStore(db).assign_tool_to_agent(root, await tool_id(db, "search_web"))
    await attach_agent_resource_with_required_tools(db, root, resource_type="knowledge_base", resource_id=str(kb_id))
    await attach_agent_resource_with_required_tools(db, root, resource_type="skill", resource_id=str(skill_id))
    rows = await assignments(db, root)
    assert rows["retrieval"].config["_required_by"] == ["Knowledge bases", f"Skill: {root}"]
    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(session, root, kb_ids=[])
        await session.commit()
    rows = await assignments(db, root)
    assert rows["retrieval"].is_active is True
    assert rows["retrieval"].config["_required_by"] == [f"Skill: {root}"]
    assert rows["read_kb_document"].is_active is True
    assert rows["read_kb_document"].config["_required_by"] == ["Tool: retrieval"]
    # Echoing the old effective catalog on the same save must not pin implicit tools.
    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(
            session, root, skill_ids=[], tool_ids=[await tool_id(db, name) for name in rows]
        )
        await session.commit()
    rows = await assignments(db, root)
    assert "retrieval" not in rows
    assert "read_kb_document" not in rows
    assert "load_skill" not in rows
    assert rows["search_web"].is_active is True
    assert rows["search_web"].assignment_source == "user"


async def test_artifact_authoring_tools_are_managed_and_removed_with_the_last_artifact(state):
    """Fails when an agent holding only an authored artifact type cannot load its spec, read it or revise it."""
    db, root, _ = state
    artifact_id = uuid4()
    async with db.async_session_factory() as session:
        session.add(ArtifactModel(id=artifact_id, name=root, label="Fixture", description="fixture"))
        await session.commit()
    await attach_agent_resource_with_required_tools(db, root, resource_type="artifact", resource_id=str(artifact_id))
    rows = await assignments(db, root)
    authoring = ("load_artifact_spec", "read_artifact", "update_artifact")
    assert [(rows[name].assignment_source, rows[name].config["_required_by"]) for name in authoring] == [
        ("system_default", ["Artifacts"])
    ] * 3
    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(session, root, artifact_ids=[])
        await session.commit()
    assert set(authoring).isdisjoint(await assignments(db, root))


async def test_create_artifact_is_granted_only_by_a_capability_that_needs_an_id_mid_turn(state):
    """Fails when create_artifact is granted without a dependency, or a dependency stops granting it."""
    db, root, _ = state
    await sync_agent_tool_requirements(db, agent_ids=[root])
    assert "create_artifact" not in await assignments(db, root)

    await AgentCatalogStore(db).assign_tool_to_agent(root, await tool_id(db, "save_as_file"))
    creator = (await assignments(db, root))["create_artifact"]
    assert (creator.is_active, creator.assignment_source, creator.config["_required_by"]) == (
        True,
        "system_default",
        ["Tool: save_as_file"],
    )
    await AgentCatalogStore(db).unassign_tool_from_agent(root, await tool_id(db, "save_as_file"))
    assert "create_artifact" not in await assignments(db, root)

    template_id = uuid4()
    async with db.async_session_factory() as session:
        session.add(
            ArtifactModel(
                id=template_id,
                name=root,
                label="Template",
                description="fixture",
                mdx_source="@surface fixture catalog=basic",
                example_data={"rows": []},
                supports_streaming=False,
            )
        )
        await session.commit()
    await attach_agent_resource_with_required_tools(db, root, resource_type="artifact", resource_id=str(template_id))
    assert (await assignments(db, root))["create_artifact"].config["_required_by"] == ["Artifact templates"]
    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(session, root, artifact_ids=[])
        await session.commit()
    assert "create_artifact" not in await assignments(db, root)


async def test_missing_prerequisite_rolls_back_resource_attachment(state):
    db, root, _ = state
    skill_id = uuid4()
    async with db.async_session_factory() as session:
        session.add(SkillModel(id=skill_id, name=root, description="fixture", required_tools=["missing_tool"]))
        await session.commit()
    with pytest.raises(ValueError, match="missing_tool"):
        await attach_agent_resource_with_required_tools(db, root, resource_type="skill", resource_id=str(skill_id))
    async with db.async_session_factory() as session:
        assert await session.scalar(text("SELECT count(*) FROM agent_skills WHERE agent_id = :id"), {"id": root}) == 0
    assert await assignments(db, root) == {}


async def test_convergence_is_idempotent_and_query_count_is_independent_of_agent_count(state):
    db, root, child = state
    await sync_agent_tool_requirements(db, agent_ids=[root, child])
    before = (await assignments(db, root))["get_cached_result"].updated_at
    extra_ids = [f"{root}-scale-{index}" for index in range(20)]
    async with db.async_session_factory() as session:
        session.add_all(Agent(id=agent_id, name=agent_id) for agent_id in extra_ids)
        await session.commit()
    counts = []
    for ids in ([root], [root, child, *extra_ids]):
        statements = []

        def record(_conn, _cursor, statement, _parameters, _context, _many, statements=statements):
            statements.append(statement)

        event.listen(db.engine.sync_engine, "before_cursor_execute", record)
        try:
            await sync_agent_tool_requirements(db, agent_ids=ids)
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", record)
        counts.append(len(statements))
    async with db.async_session_factory() as session:
        await session.execute(text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": extra_ids})
        await session.commit()
    assert counts[0] == counts[1]
    assert (await assignments(db, root))["get_cached_result"].updated_at == before
    async with db.async_session_factory() as session:
        requirements = await get_agent_tool_requirements(session, [root, child])
    assert set(requirements) == {root, child}
    assert all(
        set(tools)
        == {
            "get_current_time",
            "get_cached_result",
            "search_current_conversation",
            "search_past_conversations",
            "read_conversation",
            "read_attachment",
            "search_attachments",
            "search_attachment_text",
            "get_mention_context",
        }
        for tools in requirements.values()
    )


async def test_planning_is_optional_and_its_updater_follows_assignment_lifecycle(state):
    db, root, _ = state
    await sync_agent_tool_requirements(db, agent_ids=[root])
    assert "planning" not in await assignments(db, root)
    assert "update_artifact" not in await assignments(db, root)
    await AgentCatalogStore(db).assign_tool_to_agent(root, await tool_id(db, "planning"))
    updater = (await assignments(db, root))["update_artifact"]
    assert updater.is_active is True
    assert updater.config["_required_by"] == ["Artifacts", "Skill: planning"]
    with pytest.raises(RequiredToolError, match="Artifacts, Skill: planning"):
        await AgentCatalogStore(db).unassign_tool_from_agent(root, await tool_id(db, "update_artifact"))
    await AgentCatalogStore(db).unassign_tool_from_agent(root, await tool_id(db, "planning"))
    assert "update_artifact" not in await assignments(db, root)
    await AgentCatalogStore(db).assign_tool_to_agent(root, await tool_id(db, "update_artifact"))
    await AgentCatalogStore(db).assign_tool_to_agent(root, await tool_id(db, "planning"))
    # The generic editor has no plan-specific producer dependency.
    await AgentCatalogStore(db).unassign_tool_from_agent(root, await tool_id(db, "planning"))
    rows = await assignments(db, root)
    assert rows["update_artifact"].assignment_source == "user"


async def test_skill_tool_requirements_expand_companions_and_remove_the_whole_implicit_chain(state):
    db, root, _ = state
    skill_id = str(uuid4())
    async with db.async_session_factory() as session:
        await session.execute(
            text("""INSERT INTO skills (id, name, description, required_tools, archived_at)
                    VALUES (CAST(:id AS uuid), :name, 'Planning workflow', '["planning"]', NULL)"""),
            {"id": skill_id, "name": root},
        )
        await session.commit()
    await AgentCatalogStore(db).assign_skill(root, skill_id)
    rows = await assignments(db, root)
    assert rows["planning"].is_active is True
    assert rows["update_artifact"].is_active is True
    assert rows["update_artifact"].config["_required_by"] == ["Artifacts", "Skill: planning"]
    await AgentCatalogStore(db).unassign_skill(root, skill_id)
    rows = await assignments(db, root)
    assert {"planning", "update_artifact", "load_skill"}.isdisjoint(rows)


@pytest.mark.parametrize("inactive", [False, True], ids=["active-owner", "inactive-owner"])
async def test_skill_deletion_reconciles_all_owners_with_bounded_queries(state, inactive):
    """Deletion releases implicit grants, preserving shared, explicit and disabled choices."""
    db, root, _ = state
    counts = []
    for count in (1, 20):
        skill_id, shared_id = uuid4(), uuid4()
        managed = [f"{root}-managed-{count}-{index}" for index in range(count)]
        shared, explicit = f"{root}-shared-{count}", f"{root}-explicit-{count}"
        agent_ids = [*managed, shared, explicit]
        try:
            async with db.async_session_factory() as session:
                session.add_all(Agent(id=agent_id, name=agent_id) for agent_id in agent_ids)
                session.add_all(
                    SkillModel(id=key, name=name, description="lifecycle fixture", required_tools=["search_web"])
                    for key, name in ((skill_id, f"{root}-deleted-{count}"), (shared_id, shared))
                )
                await session.commit()
            search_id = await tool_id(db, "search_web")
            await AgentCatalogStore(db).unassign_tool_from_agent(managed[0], search_id)
            await AgentCatalogStore(db).assign_tool_to_agent(explicit, search_id)
            for agent_id in agent_ids:
                await AgentCatalogStore(db).assign_skill(agent_id, str(skill_id))
            await AgentCatalogStore(db).assign_skill(shared, str(shared_id))
            if inactive:
                async with db.async_session_factory() as session:
                    await session.execute(
                        text("UPDATE agents SET archived_at = now() WHERE id=ANY(:ids)"), {"ids": agent_ids}
                    )
                    await session.commit()
            statements = []

            def record(_conn, _cursor, statement, _parameters, _context, _many, statements=statements):
                statements.append(statement)

            event.listen(db.engine.sync_engine, "before_cursor_execute", record)
            try:
                assert await ContentCatalogStore(db).delete_db_skill(str(skill_id)) is True
            finally:
                event.remove(db.engine.sync_engine, "before_cursor_execute", record)
            counts.append(len(statements))
            if inactive:
                async with db.async_session_factory() as session:
                    await session.execute(
                        text("UPDATE agents SET archived_at = NULL WHERE id=ANY(:ids)"), {"ids": agent_ids}
                    )
                    await session.commit()
            for index, agent_id in enumerate(managed):
                rows = await assignments(db, agent_id)
                assert "load_skill" not in rows
                assert rows["get_cached_result"].is_active is True
                if index == 0:
                    assert rows["search_web"].is_active is False
                    assert rows["search_web"].assignment_source == "user"
                    assert rows["search_web"].config == {}
                else:
                    assert "search_web" not in rows
            shared_rows, explicit_rows = await assignments(db, shared), await assignments(db, explicit)
            assert shared_rows["search_web"].is_active is True
            assert shared_rows["search_web"].config["_required_by"] == [f"Skill: {shared}"]
            assert shared_rows["load_skill"].is_active is True
            assert explicit_rows["search_web"].is_active is True
            assert explicit_rows["search_web"].assignment_source == "user"
            assert explicit_rows["search_web"].config == {}
            assert "load_skill" not in explicit_rows
            with pytest.raises(AgentToolAuthorityError, match="search_web"):
                await require_active_agent_tools(db, managed[0], ["search_web"])
            with pytest.raises(ValueError, match="Skill ids not found or inactive"):
                await AgentCatalogStore(db).assign_skill(managed[0], str(skill_id))
        finally:
            async with db.async_session_factory() as session:
                await session.execute(text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": agent_ids})
                await session.execute(
                    text("DELETE FROM skills WHERE id = ANY(CAST(:ids AS uuid[]))"),
                    {"ids": [str(skill_id), str(shared_id)]},
                )
                await session.commit()
    assert counts[0] == counts[1]


@pytest.mark.parametrize("inactive", [False, True], ids=["active-owner", "inactive-owner"])
async def test_artifact_archive_converges_shared_owners(state, inactive):
    """Archiving (``DELETE /artifact-types/{id}``) releases a required tool only with its last owner."""
    from tests.fixtures.principals import authenticated_principal_fixture

    db, root, explicit = state
    principal = authenticated_principal_fixture(
        user_id="dev|local-dev-user", email="admin@example.com", tenant_name=os.environ["TENANT"]
    )
    artifact_id, other_id = uuid4(), uuid4()
    artifact_name, other_name = f"archive_{artifact_id.hex}", f"archive_{other_id.hex}"
    loader_id = await tool_id(db, "load_artifact_spec")
    try:
        async with db.async_session_factory() as session:
            session.add_all(
                ArtifactModel(
                    id=key,
                    name=name,
                    label="Fixture",
                    description="archive lifecycle fixture",
                    created_by_user_id=principal.user_id,
                )
                for key, name in ((artifact_id, artifact_name), (other_id, other_name))
            )
            await session.commit()
        for agent_id in (root, explicit):
            await AgentCatalogStore(db).assign_artifact(agent_id, str(artifact_id))
        await AgentCatalogStore(db).assign_artifact(root, str(other_id))
        await AgentCatalogStore(db).assign_tool_to_agent(explicit, loader_id)
        if inactive:
            await AgentCatalogStore(db).update_agent(root, {"is_active": False})
            await AgentCatalogStore(db).update_agent(explicit, {"is_active": False})
        assert await CatalogWrites(db).archive_db_artifact(str(artifact_id), artifact_name) is True
        assert (await assignments(db, root))["load_artifact_spec"].is_active is True
        assert await CatalogWrites(db).archive_db_artifact(str(artifact_id), artifact_name) is False
        assert await CatalogWrites(db).archive_db_artifact(str(other_id), other_name) is True
        assert "load_artifact_spec" not in await assignments(db, root)
        if inactive:
            await AgentCatalogStore(db).update_agent(root, {"is_active": True})
            await AgentCatalogStore(db).update_agent(explicit, {"is_active": True})
        await require_active_agent_tools(db, root, ["get_cached_result"])
        assert (await assignments(db, explicit))["load_artifact_spec"].assignment_source == "user"
        assert set(await AgentAssignmentStore(db).get_artifacts(root)) == {str(artifact_id), str(other_id)}
        with pytest.raises(AgentToolAuthorityError, match="load_artifact_spec"):
            await require_active_agent_tools(db, root, ["load_artifact_spec"])
        with pytest.raises(ValueError, match="Artifact ids not found or inactive"):
            await AgentCatalogStore(db).assign_artifact(root, str(artifact_id))
    finally:
        async with db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM artifacts WHERE id=ANY(CAST(:ids AS uuid[]))"),
                {"ids": [str(artifact_id), str(other_id)]},
            )
            await session.commit()


@pytest.mark.parametrize("kind", ["skill", "artifact"])
async def test_catalog_removal_waits_for_inflight_new_assignment_before_releasing_tools(state, kind):
    """A just-committed owner cannot escape catalog removal's reconciliation."""
    import asyncio

    db, root, _ = state
    resource_id = uuid4()
    table = "skills" if kind == "skill" else "artifacts"
    model = (
        SkillModel(id=resource_id, name=root, description="concurrent fixture", required_tools=["search_web"])
        if kind == "skill"
        else ArtifactModel(id=resource_id, name=root, label="Fixture", description="concurrent fixture")
    )
    async with db.async_session_factory() as session:
        session.add(model)
        await session.commit()
    requested, pid = asyncio.Event(), []

    def observe(connection, _cursor, statement, _parameters, _context, _many):
        if statement.startswith(f"SELECT id, name FROM {table} WHERE id") and " FOR " in statement:
            pid.append(connection.connection.driver_connection.get_server_pid())
            requested.set()

    event.listen(db.engine.sync_engine, "before_cursor_execute", observe)
    task = None
    try:
        async with db.async_session_factory() as writer:
            await writer.begin()
            if kind == "skill":
                await AgentCatalogStore(db).assign_skill(root, str(resource_id), session=writer)
                remove = ContentCatalogStore(db).delete_db_skill(str(resource_id))
            else:
                await AgentCatalogStore(db).replace_agent_assignments_in_session(
                    writer, root, artifact_ids=[str(resource_id)]
                )
                remove = CatalogWrites(db).archive_db_artifact(str(resource_id), root)
            task = asyncio.create_task(remove)
            await asyncio.wait_for(requested.wait(), timeout=5)
            async with db.async_session_factory() as observer:
                async with asyncio.timeout(5):
                    while not await observer.scalar(
                        text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pid[0]}
                    ):
                        await asyncio.sleep(0)
            await writer.commit()
        assert await asyncio.wait_for(task, timeout=10) is True
        tool = "search_web" if kind == "skill" else "load_artifact_spec"
        assert tool not in await assignments(db, root)
        with pytest.raises(AgentToolAuthorityError, match=tool):
            await require_active_agent_tools(db, root, [tool])
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", observe)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_bulk_default_resources_preserve_opt_outs_and_seed_with_flat_query_count(state):
    db, root, _ = state
    counts = []
    for count in (1, 20):
        skill_id, artifact_id = uuid4(), uuid4()
        agents, opted_out = [str(uuid4()) for _ in range(count)], str(uuid4())
        all_agents = [*agents, opted_out]
        try:
            async with db.async_session_factory() as session:
                session.add_all(Agent(id=key, name=f"{root}-{key}") for key in all_agents)
                session.add(SkillModel(id=skill_id, name=f"{root}-seed-{count}", description="seed fixture"))
                session.add(
                    ArtifactModel(id=artifact_id, name=f"seed_{artifact_id.hex}", label="Seed", description="seed")
                )
                await session.flush()
                await session.execute(
                    text("INSERT INTO agent_skills(agent_id,skill_id,archived_at) VALUES (:a,:s,now())"),
                    {"a": opted_out, "s": skill_id},
                )
                await session.execute(
                    text(
                        "INSERT INTO agent_artifacts(agent_id,artifact_id,archived_at,assignment_source) VALUES "
                        "(:a,:r,now(),'user')"
                    ),
                    {"a": opted_out, "r": artifact_id},
                )
                await session.commit()
            statements = []

            def record(_conn, _cursor, statement, _parameters, _context, _many, statements=statements):
                statements.append(statement)

            event.listen(db.engine.sync_engine, "before_cursor_execute", record)
            bindings = {
                "skill_assignments": [(key, str(skill_id)) for key in all_agents],
                "artifact_assignments": [(key, str(artifact_id)) for key in all_agents],
            }
            try:
                assert await AgentCatalogStore(db).assign_default_resources_if_absent(**bindings) == (count, count)
            finally:
                event.remove(db.engine.sync_engine, "before_cursor_execute", record)
            counts.append(len(statements))
            assert await AgentCatalogStore(db).assign_default_resources_if_absent(**bindings) == (0, 0)
            assert await AgentAssignmentStore(db).get_skills_by_agent_ids(all_agents) == {
                key: [str(skill_id)] if key != opted_out else [] for key in all_agents
            }
            assert await AgentAssignmentStore(db).get_artifacts_by_agent_ids(all_agents) == {
                key: [str(artifact_id)] if key != opted_out else [] for key in all_agents
            }
            async with db.async_session_factory() as session:
                assert (
                    await session.scalar(
                        text("SELECT assignment_source FROM agent_artifacts WHERE agent_id=:a"), {"a": opted_out}
                    )
                    == "user"
                )
        finally:
            async with db.async_session_factory() as session:
                await session.execute(text("DELETE FROM agents WHERE id=ANY(:ids)"), {"ids": all_agents})
                await session.execute(text("DELETE FROM skills WHERE id=:id"), {"id": skill_id})
                await session.execute(text("DELETE FROM artifacts WHERE id=:id"), {"id": artifact_id})
                await session.commit()
    assert counts[0] == counts[1]


@pytest.mark.parametrize("kind", ["skill", "artifact"])
@pytest.mark.parametrize("inactive", [False, True], ids=["active-owner", "inactive-owner"])
async def test_catalog_pause_preserves_choices_and_releases_only_last_managed_owner(state, kind, inactive):
    db, root, explicit = state
    ids = [uuid4(), uuid4()]
    table = "skills" if kind == "skill" else "artifacts"
    tool = "search_web" if kind == "skill" else "load_artifact_spec"
    toggle = (
        (lambda resource_id, available: ContentCatalogStore(db).update_db_skill(resource_id, available=available))
        if kind == "skill"
        else (
            lambda resource_id, available: CatalogWrites(db).update_db_artifact(
                resource_id, "", None, available=available
            )
        )
    )
    store = AgentCatalogStore(db)
    assign = store.assign_skill if kind == "skill" else store.assign_artifact
    assignment_store = AgentAssignmentStore(db)
    get = assignment_store.get_skills if kind == "skill" else assignment_store.get_artifacts
    try:
        async with db.async_session_factory() as session:
            for resource_id in ids:
                session.add(
                    SkillModel(id=resource_id, name=f"pause-{resource_id}", description="pause", required_tools=[tool])
                    if kind == "skill"
                    else ArtifactModel(
                        id=resource_id, name=f"pause_{resource_id.hex}", label="Pause", description="pause"
                    )
                )
            await session.commit()
        for resource_id in ids:
            await assign(root, str(resource_id))
        await assign(explicit, str(ids[0]))
        await AgentCatalogStore(db).assign_tool_to_agent(explicit, await tool_id(db, tool))
        if inactive:
            await AgentCatalogStore(db).update_agent(root, {"is_active": False})
            await AgentCatalogStore(db).update_agent(explicit, {"is_active": False})
            async with db.async_session_factory() as session:
                assert root not in await get_agent_tool_requirements(session)
                requested = await get_agent_tool_requirements(session, [root])
                assert "get_cached_result" in requested[root]
        await toggle(str(ids[0]), False)
        assert (await assignments(db, root))[tool].is_active
        await toggle(str(ids[1]), False)
        assert tool not in await assignments(db, root)
        if inactive:
            await AgentCatalogStore(db).update_agent(root, {"is_active": True})
            await AgentCatalogStore(db).update_agent(explicit, {"is_active": True})
        await require_active_agent_tools(db, root, ["get_cached_result"])
        assert set(await get(root)) == {str(key) for key in ids}
        assert (await assignments(db, explicit))[tool].assignment_source == "user"
        with pytest.raises(AgentToolAuthorityError, match=tool):
            await require_active_agent_tools(db, root, [tool])
        await toggle(str(ids[0]), True)
        assert (await assignments(db, root))[tool].config[REQUIREMENT_CONFIG_KEY] is True
        await require_active_agent_tools(db, root, [tool])
    finally:
        async with db.async_session_factory() as session:
            await session.execute(
                text(f"DELETE FROM {table} WHERE id=ANY(CAST(:ids AS uuid[]))"), {"ids": [str(key) for key in ids]}
            )
            await session.commit()


@pytest.mark.parametrize("writer", ["update", "upsert"])
async def test_skill_requirement_edits_reconcile_all_consumers_atomically_with_flat_query_count(state, writer):
    db, root, _ = state
    counts = []
    assignment_counts = []
    preview_counts = []
    for count in (1, 20):
        skill_id = str(uuid4())
        name = f"{root}-edit-{count}"
        agents = [str(uuid4()) for _ in range(count)]
        try:
            async with db.async_session_factory() as session:
                session.add_all(Agent(id=key, name=f"{name}-{key}") for key in agents)
                session.add(SkillModel(id=skill_id, name=name, description="atomic", body="old"))
                await session.commit()
            statements = []

            def record(_conn, _cursor, statement, _parameters, _context, _many, statements=statements):
                statements.append(statement)

            event.listen(db.engine.sync_engine, "before_cursor_execute", record)
            try:
                async with db.async_session_factory() as session, session.begin():
                    await AgentCatalogStore(db).assign_skill_to_agents(agents, skill_id, session=session)
                assignment_counts.append(len(statements))
                statements.clear()
                if writer == "update":
                    async with db.async_session_factory() as session:
                        preview = await preview_skill_tool_grants(session, name, ["search_web"])
                    assert {key: tools for key, _, tools in preview} == {key: ["search_web"] for key in agents}
                    preview_counts.append(len(statements))
                    statements.clear()
                    await ContentCatalogStore(db).update_db_skill(skill_id, body="new", required_tools=["search_web"])
                else:
                    await ContentCatalogStore(db).upsert_db_skill(
                        id=skill_id, name=name, description="atomic", body="new", required_tools=["search_web"]
                    )
            finally:
                event.remove(db.engine.sync_engine, "before_cursor_execute", record)
            counts.append(len(statements))
            for agent in agents:
                assert (await assignments(db, agent))["search_web"].config[REQUIREMENT_CONFIG_KEY] is True
            await ContentCatalogStore(db).update_db_skill(skill_id, required_tools=[])
            for agent in agents:
                assert "search_web" not in await assignments(db, agent)
        finally:
            async with db.async_session_factory() as session:
                await session.execute(text("DELETE FROM agents WHERE id=ANY(:ids)"), {"ids": agents})
                await session.execute(text("DELETE FROM skills WHERE id=CAST(:id AS uuid)"), {"id": skill_id})
                await session.commit()
    if writer == "update":
        assert preview_counts[0] == preview_counts[1]
    assert counts[0] == counts[1]
    assert assignment_counts[0] == assignment_counts[1]


async def test_requirement_edit_waits_for_new_creator_and_reconciles_its_committed_owner(state):
    """A tool attaching a playbook cannot retain the playbook's old prerequisites."""
    import asyncio

    db, root, _ = state
    async with db.async_session_factory() as session:
        row = (await session.execute(text("SELECT id::text, required_tools FROM skills WHERE name='planning'"))).one()
    requested, pids = asyncio.Event(), []

    def observe(connection, _cursor, statement, _parameters, _context, _many):
        if "FROM skills" in statement and "FOR UPDATE" in statement:
            pids.append(connection.connection.driver_connection.get_server_pid())
            requested.set()

    event.listen(db.engine.sync_engine, "before_cursor_execute", observe)
    task = None
    try:
        async with db.async_session_factory() as writer:
            await writer.begin()
            await AgentCatalogStore(db).assign_tool_to_agent(root, await tool_id(db, "planning"), session=writer)
            task = asyncio.create_task(
                ContentCatalogStore(db).update_db_skill(row.id, required_tools=[*row.required_tools, "search_web"])
            )
            await asyncio.wait_for(requested.wait(), timeout=5)
            async with db.async_session_factory() as observer:
                async with asyncio.timeout(5):
                    while not await observer.scalar(
                        text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pids[0]}
                    ):
                        await asyncio.sleep(0)
            await writer.commit()
        await asyncio.wait_for(task, timeout=10)
        assert (await assignments(db, root))["search_web"].config[REQUIREMENT_CONFIG_KEY] is True
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", observe)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await ContentCatalogStore(db).update_db_skill(row.id, required_tools=row.required_tools)


async def test_requirement_edits_serialize_new_indirect_consumer_before_dependency_edit(state, monkeypatch):
    """An edit introducing a producer is itself a new consumer of its playbook."""
    import asyncio

    import framework.catalog_authoring.content_catalog_store as catalog

    db, root, _ = state
    custom = await ContentCatalogStore(db).create_db_skill(
        name=root, description="edit race", body="", created_by_user_id=None
    )
    await AgentCatalogStore(db).assign_skill(root, custom["id"])
    async with db.async_session_factory() as session:
        planning = (
            await session.execute(text("SELECT id::text, required_tools FROM skills WHERE name='planning'"))
        ).one()
    converged, release, requested, pids = asyncio.Event(), asyncio.Event(), asyncio.Event(), []
    real_sync = catalog.sync_agents_for_tool_skill

    async def pause_after_convergence(db, name, *, session=None):
        await real_sync(db, name, session=session)
        if name == root:
            converged.set()
            await release.wait()

    monkeypatch.setattr(catalog, "sync_agents_for_tool_skill", pause_after_convergence)

    def observe(connection, _cursor, statement, parameters, _context, _many):
        if "pg_advisory_xact_lock" in statement and converged.is_set():
            pids.append(connection.connection.driver_connection.get_server_pid())
            requested.set()

    first = asyncio.create_task(ContentCatalogStore(db).update_db_skill(custom["id"], required_tools=["planning"]))
    second = None
    try:
        await asyncio.wait_for(converged.wait(), timeout=5)
        event.listen(db.engine.sync_engine, "before_cursor_execute", observe)
        second = asyncio.create_task(
            ContentCatalogStore(db).update_db_skill(
                planning.id, required_tools=[*planning.required_tools, "search_web"]
            )
        )
        await asyncio.wait_for(requested.wait(), timeout=5)
        async with db.async_session_factory() as observer:
            async with asyncio.timeout(5):
                while not await observer.scalar(
                    text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pids[0]}
                ):
                    await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=10)
        assert (await assignments(db, root))["search_web"].config[REQUIREMENT_CONFIG_KEY] is True
    finally:
        release.set()
        event.remove(db.engine.sync_engine, "before_cursor_execute", observe)
        for task in (first, second):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        await ContentCatalogStore(db).update_db_skill(planning.id, required_tools=planning.required_tools)


async def test_deleted_indirect_playbook_releases_tools_and_seed_restoration_converges(state):
    db, root, _ = state
    planning = await ContentCatalogStore(db).get_db_skill(name="planning", include_unavailable=True)
    assert planning is not None
    try:
        await ContentCatalogStore(db).update_db_skill(
            planning["id"], required_tools=[*planning["required_tools"], "search_web"]
        )
        await AgentCatalogStore(db).assign_tool_to_agent(root, await tool_id(db, "planning"))
        assert "search_web" in await assignments(db, root)
        assert await ContentCatalogStore(db).delete_db_skill(planning["id"])
        rows = await assignments(db, root)
        assert rows["planning"].assignment_source == "user"
        assert "search_web" not in rows
        await ContentCatalogStore(db).upsert_db_skill(
            id=planning["id"],
            name="planning",
            description=planning["description"],
            body=planning["body"],
            required_tools=[*planning["required_tools"], "search_web"],
            is_system_skill=planning["is_system_skill"],
        )
        assert (await assignments(db, root))["search_web"].config[REQUIREMENT_CONFIG_KEY] is True
    finally:
        await ContentCatalogStore(db).upsert_db_skill(
            id=planning["id"],
            name="planning",
            description=planning["description"],
            body=planning["body"],
            required_tools=planning["required_tools"],
            is_system_skill=planning["is_system_skill"],
        )


async def test_artifact_seed_restoration_converges_existing_direct_owners(state):
    db, root, _ = state
    artifact_id = str(uuid4())
    name = f"seed_restore_{uuid4().hex}"
    fields = {"description": "restore", "body": "", "label": "Restore", "icon": "description"}
    try:
        await ContentCatalogStore(db).upsert_db_artifact(id=artifact_id, name=name, **fields)
        await AgentCatalogStore(db).assign_artifact(root, artifact_id)
        assert "load_artifact_spec" in await assignments(db, root)
        assert await CatalogWrites(db).archive_db_artifact(artifact_id, name)
        assert "load_artifact_spec" not in await assignments(db, root)
        await ContentCatalogStore(db).upsert_db_artifact(id=artifact_id, name=name, **fields)
        assert (await assignments(db, root))["load_artifact_spec"].config[REQUIREMENT_CONFIG_KEY] is True
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM artifacts WHERE id=CAST(:id AS uuid)"), {"id": artifact_id})
            await session.commit()


async def test_partial_resource_edit_does_not_relock_preserved_tool_graph_after_agent_lock(state, monkeypatch):
    """A partial settings edit and an existing producer's playbook edit converge without deadlock."""
    import asyncio

    import framework.catalog_authoring.content_catalog_store as catalog

    db, root, _ = state
    skill = await ContentCatalogStore(db).create_db_skill(
        name=root, description="partial edit", body="", created_by_user_id=None
    )
    await AgentCatalogStore(db).assign_tool_to_agent(root, await tool_id(db, "planning"))
    planning = await ContentCatalogStore(db).get_db_skill(name="planning", include_unavailable=True)
    locked, partial_ready = asyncio.Event(), asyncio.Event()
    real_locker = catalog.lock_catalog_resource_assignments
    real_update = AgentCatalogStore.update_agent_configuration_in_session

    async def pause_metadata(session, **kwargs):
        if kwargs.get("tool_names") == ["search_web"]:
            locked.set()
            await partial_ready.wait()
        await real_locker(session, **kwargs)

    async def release_metadata(*args, **kwargs):
        partial_ready.set()
        return await real_update(*args, **kwargs)

    monkeypatch.setattr(catalog, "lock_catalog_resource_assignments", pause_metadata)
    monkeypatch.setattr(AgentCatalogStore, "update_agent_configuration_in_session", release_metadata)
    writer = asyncio.create_task(ContentCatalogStore(db).update_db_skill(planning["id"], required_tools=["search_web"]))
    partial = None
    try:
        await asyncio.wait_for(locked.wait(), timeout=5)
        partial = asyncio.create_task(update_agent_configuration(db, root, {}, skill_ids=[skill["id"]]))
        await asyncio.wait_for(asyncio.gather(writer, partial), timeout=10)
        rows = await assignments(db, root)
        assert rows["planning"].assignment_source == "user"
        assert rows["search_web"].config[REQUIREMENT_CONFIG_KEY] is True
        assert await AgentAssignmentStore(db).get_skills(root) == [skill["id"]]
    finally:
        partial_ready.set()
        for task in (writer, partial):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        await ContentCatalogStore(db).update_db_skill(planning["id"], required_tools=planning["required_tools"])


async def test_edit_settings_resource_callable_preserves_choices_and_rolls_back_conflicts(state, monkeypatch):
    from framework.exceptions import ToolError
    from framework.tools.runtime_context import build_tool_runtime_context
    from tools.settings import edit_settings as settings

    db, root, _ = state

    async def database():
        return db

    monkeypatch.setattr(settings, "get_database", database)
    monkeypatch.setattr("framework.database.admin_audit_store.get_database", database)
    monkeypatch.setattr(settings, "get_is_tenant_admin", lambda: True)
    runtime = build_tool_runtime_context(
        call_id="resource-settings", tenant_id=os.environ["TENANT"], user_id=str(uuid4()), agent_id=root
    )
    skill = await ContentCatalogStore(db).create_db_skill(
        name=root, description="settings", body="", required_tools=["search_web"], created_by_user_id=None
    )
    async with db.async_session_factory() as session:
        await session.execute(text("UPDATE agents SET is_system_agent=false WHERE id=:id"), {"id": root})
        await session.commit()
    search = await tool_id(db, "search_web")
    planner = await tool_id(db, "planning")
    await AgentCatalogStore(db).assign_tool_to_agent(root, planner, {"require_approval": True})
    await AgentCatalogStore(db).assign_tool_to_agent(root, search)
    await AgentCatalogStore(db).unassign_tool_from_agent(root, search)

    async def edit(skill_ids=None, *, description=None, tool_ids=None):
        changes = []
        if skill_ids is not None:
            changes.append({"path": "resources.skillIds", "value": skill_ids})
        if tool_ids is not None:
            changes.append({"path": "resources.toolIds", "value": tool_ids})
        if description is not None:
            changes.append({"path": "profile.description", "value": description})
        return await settings.edit_settings(
            scope="agent",
            changes=[settings.EditSettingChange.model_validate(change) for change in changes],
            runtime=runtime,
        )

    try:

        async def effective_ids():
            async with db.async_session_factory() as session:
                return set(
                    (
                        await session.execute(
                            text("SELECT tool_id::text FROM agent_tools WHERE agent_id=:id AND archived_at IS NULL"),
                            {"id": root},
                        )
                    ).scalars()
                )

        result = await edit([skill["id"]], tool_ids=[planner])
        assert result.values[0].value == [skill["id"]]
        assert set(result.values[1].value) == await effective_ids()
        rows = await assignments(db, root)
        assert rows["planning"].assignment_source == "user"
        assert rows["planning"].config["require_approval"] is True
        assert rows["search_web"].config[USER_DISABLED_CONFIG_KEY] is True
        await edit([])
        rows = await assignments(db, root)
        assert rows["search_web"].is_active is False
        assert rows["search_web"].assignment_source == "user"
        assert rows["planning"].assignment_source == "user"
        cleared = await edit(tool_ids=[])
        expected = await effective_ids()
        assert expected
        assert set(cleared.values[0].value) == expected
        async with db.async_session_factory() as session:
            after = (
                await session.execute(
                    text("SELECT after FROM admin_audit_events WHERE resource_id=:id ORDER BY created_at DESC LIMIT 1"),
                    {"id": root},
                )
            ).scalar_one()
        assert set(after["resources.toolIds"]) == expected
        before = (await AgentDefinitionStore(db).get_agent(root)).description
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE tools SET available = false WHERE id=CAST(:id AS uuid)"), {"id": search})
            await session.commit()

        # A disabled required tool is a non-retryable invalid selection that names the tool.
        with pytest.raises(ToolError, match="Required tools are missing or unavailable: search_web") as rejected:
            await edit([skill["id"]], description="must roll back")
        assert rejected.value.error_type == "INVALID_SETTING_VALUE"
        assert (await AgentDefinitionStore(db).get_agent(root)).description == before
        assert await AgentAssignmentStore(db).get_skills(root) == []
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    text("SELECT count(*) FROM admin_audit_events WHERE resource_id=:id"), {"id": root}
                )
                == 3
            )
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE tools SET available = true WHERE id=CAST(:id AS uuid)"), {"id": search})
            await session.execute(text("DELETE FROM admin_audit_events WHERE resource_id=:id"), {"id": root})
            await session.commit()


async def test_assigned_skill_refresh_retains_paused_roots_and_never_revives_removed_assignments(state, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.api_errors import ApiError, api_error_handler
    from app.endpoints import agent_assignment_routes, skills
    from app.middleware.auth0_middleware import get_current_user
    from tests.fixtures.principals import authenticated_principal_fixture

    db, root, _ = state
    await AgentCatalogStore(db).update_agent(root, {"is_system_agent": False})
    skill = await ContentCatalogStore(db).create_db_skill(
        name=root, description="paused registration", body="", required_tools=["search_web"], created_by_user_id=None
    )
    await AgentCatalogStore(db).assign_skill(root, skill["id"])
    await ContentCatalogStore(db).update_db_skill(skill["id"], available=False)
    admin = authenticated_principal_fixture(
        user_id="auth0|tenant-admin", tenant_name=os.environ["TENANT"], token_scopes=("agentflow:admin",)
    )
    ordinary = authenticated_principal_fixture(user_id="ordinary-user", tenant_name=os.environ["TENANT"])

    async def database():
        return db

    monkeypatch.setattr(skills, "get_database", database)
    monkeypatch.setattr(agent_assignment_routes, "get_database", database)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(skills.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: admin
    path = f"/api/v1/agents/{root}/skills"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(path)).json() == []
        paused = await client.get(path, params={"include_unavailable": "true"})
        assert paused.status_code == 200
        assert [(row["id"], row["available"]) for row in paused.json()] == [(skill["id"], False)]
        assert "search_web" not in await assignments(db, root)
        app.dependency_overrides[get_current_user] = lambda: ordinary
        assert (await client.get(path, params={"include_unavailable": "true"})).status_code == 403
        app.dependency_overrides[get_current_user] = lambda: admin
        await AgentCatalogStore(db).unassign_skill(root, skill["id"])
        for available in (False, True):
            await ContentCatalogStore(db).update_db_skill(skill["id"], available=available)
            assert (await client.get(path)).json() == []
            assert (await client.get(path, params={"include_unavailable": "true"})).json() == []
        assert await AgentAssignmentStore(db).get_skills(root) == []
        assert "search_web" not in await assignments(db, root)


async def test_single_removal_of_an_included_playbook_conflicts_and_explicit_saves_claim_artifact_intent(state):
    db, root, _ = state
    async with db.async_session_factory() as session:
        planning_skill_id = await session.scalar(text("SELECT id::text FROM skills WHERE name = 'planning'"))
    await AgentCatalogStore(db).assign_tool_to_agent(root, await tool_id(db, "planning"))
    await AgentCatalogStore(db).assign_skill(root, planning_skill_id)

    # The planning tool still includes its playbook, so removing only the explicit skill is refused atomically.
    with pytest.raises(RequiredResourceError, match="tool 'planning'"):
        await AgentCatalogStore(db).unassign_skill(root, planning_skill_id)
    assert planning_skill_id in await AgentAssignmentStore(db).get_skills(root)

    # The explicit playbook requires the planning tool as well, so the pair is removed by one full save.
    with pytest.raises(RequiredToolError, match="Skill: planning"):
        await AgentCatalogStore(db).unassign_tool_from_agent(root, await tool_id(db, "planning"))
    async with db.async_session_factory() as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(session, root, tool_ids=[], skill_ids=[])
        await session.commit()
    assert planning_skill_id not in await AgentAssignmentStore(db).get_skills(root)
    assert "planning" not in {name for name, row in (await assignments(db, root)).items() if row.is_active}

    retained_id, added_id = uuid4(), uuid4()
    async with db.async_session_factory() as session:
        session.add_all(
            [
                ArtifactModel(id=retained_id, name=root, description="Seeded", label="Seeded", available=True),
                ArtifactModel(id=added_id, name=f"{root}-added", description="Chosen", label="Chosen", available=True),
            ]
        )
        await session.flush()
        await session.execute(
            text(
                "INSERT INTO agent_artifacts (agent_id, artifact_id, archived_at, assignment_source) VALUES "
                "(:agent_id, CAST(:artifact_id AS uuid), NULL, 'system_default')"
            ),
            {"agent_id": root, "artifact_id": str(retained_id)},
        )
        await session.commit()
    try:
        async with db.async_session_factory() as session:
            await AgentCatalogStore(db).replace_agent_assignments_in_session(
                session, root, artifact_ids=[str(retained_id), str(added_id)]
            )
            await session.commit()
        async with db.async_session_factory() as session:
            sources = dict(
                (
                    await session.execute(
                        text(
                            "SELECT artifact_id::text, assignment_source FROM agent_artifacts WHERE agent_id = "
                            ":agent_id AND archived_at IS NULL"
                        ),
                        {"agent_id": root},
                    )
                ).all()
            )
        assert sources == {str(retained_id): "user", str(added_id): "user"}
    finally:
        async with db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM artifacts WHERE id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": [str(retained_id), str(added_id)]},
            )
            await session.commit()
