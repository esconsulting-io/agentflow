"""Real PostgreSQL coverage for required grants, durable choices, and lifecycle cleanup."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from app.endpoints.management import _build_tool_info
from framework.database.connection import parse_database_url
from framework.database.migration_models import Agent, ArtifactModel, SkillModel, ToolModel
from framework.database.postgresql import PostgreSQLDatabase
from framework.services.agent_resource_tool_requirements import attach_agent_resource_with_required_tools
from framework.services.agent_tool_assignment_service import AgentToolAuthorityError, require_active_agent_tools
from framework.services.agent_tool_requirements import (
    REQUIREMENT_CONFIG_KEY,
    USER_DISABLED_CONFIG_KEY,
    RequiredResourceError,
    RequiredToolError,
    get_agent_tool_requirements,
    sync_agent_tool_requirements,
)
from framework.services.resource_dependencies import resource_dependencies
from framework.services.subagent_service import SubAgentService
from framework.services.tool_service import ToolService
from framework.tools.tool import Tool

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
async def state(monkeypatch):
    if not os.getenv("DATABASE_URL"):
        pytest.fail("Tool requirement integration tests require a migrated disposable DATABASE_URL")
    db = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await db.initialize()
    root, child = f"requirement-{uuid4()}", f"requirement-{uuid4()}"
    planning_skill_id = None
    names = [
        "get_cached_result",
        "search_current_conversation",
        "search_past_conversations",
        "read_conversation",
        "search_attachments",
        "read_attachment",
        "get_mention_context",
        "planning",
        "update_plan",
        "list_mcp_resources",
        "read_mcp_resource",
        "message_sub_agent",
        "get_sub_agent_progress",
        "stop_sub_agent",
        "message_parent",
        "retrieval",
        "read_kb_document",
        "load_skill",
        "load_artifact_spec",
        "search_web",
    ]
    async with db.async_session_factory() as session:
        if not await session.scalar(text("SELECT id FROM skills WHERE name = 'planning'")):
            planning_skill_id = str(uuid4())
            session.add(
                SkillModel(
                    id=planning_skill_id,
                    name="planning",
                    description="Plan playbook",
                    required_tools=["planning", "update_plan"],
                )
            )
        for name in names:
            await session.execute(
                text("""
                INSERT INTO tools (id, name, description, source, is_active)
                VALUES (:id, :name, 'Requirement fixture', 'system', true)
                ON CONFLICT (name) DO UPDATE SET is_active = true
            """),
                {"id": uuid4(), "name": name},
            )
        session.add_all([Agent(id=root, name=root), Agent(id=child, name=child)])
        await session.commit()

    async def database():
        return db

    monkeypatch.setattr("framework.services.subagent_service.get_database", database)
    monkeypatch.setattr("framework.services.tool_service.get_database", database)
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
            SELECT t.name, at.is_active, at.assignment_source, at.config, at.updated_at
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
        await db.replace_agent_assignments_in_session(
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
    info = await _build_tool_info(
        Tool(name="get_cached_result", description="fixture", func=lambda: {}),
        None,
        root,
        enabled=True,
        assignment_config=recovery.config,
        resource_graph=resource_dependencies(),
    )
    assert info.source == "system"
    assert info.required_by == ["Conversation history"]
    assert info.automatically_attached is True
    await db.replace_agent_tool_assignments(root, [await tool_id(db, "get_cached_result")])
    assert (await assignments(db, root))["get_cached_result"].config == recovery.config
    with pytest.raises(RequiredToolError, match="required for Conversation history"):
        await db.unassign_tool_from_agent(root, await tool_id(db, "get_cached_result"))


async def test_relationship_lifecycle_preserves_explicit_grants_and_restores_opt_outs(state):
    db, root, child = state
    await db.assign_tool_to_agent(root, await tool_id(db, "stop_sub_agent"))
    await db.unassign_tool_from_agent(root, await tool_id(db, "message_sub_agent"))
    await SubAgentService.set_parent_agent_ids(child, [root])
    rows = await assignments(db, root)
    assert rows["message_sub_agent"].is_active is True
    assert rows["message_sub_agent"].config[USER_DISABLED_CONFIG_KEY] is True
    assert rows["stop_sub_agent"].assignment_source == "user"
    assert (await assignments(db, child))["message_parent"].is_active is True
    with pytest.raises(RequiredToolError, match="required by an agent"):
        await ToolService.set_tool_active(await tool_id(db, "get_sub_agent_progress"), False)
    await SubAgentService.set_relationship_enabled(root, child, False)
    rows = await assignments(db, root)
    assert rows["stop_sub_agent"].is_active is True
    assert rows["stop_sub_agent"].config == {}
    assert rows["message_sub_agent"].is_active is False
    assert rows["message_sub_agent"].assignment_source == "user"
    assert rows["message_sub_agent"].config == {}
    assert "get_sub_agent_progress" not in rows
    assert "message_parent" not in await assignments(db, child)
    await SubAgentService.set_relationship_enabled(root, child, True)
    await require_active_agent_tools(db, root, ["message_sub_agent", "get_sub_agent_progress", "stop_sub_agent"])


async def test_shared_skill_and_kb_requirements_survive_until_the_last_owner(state):
    db, root, _ = state
    skill_id, kb_id = uuid4(), uuid4()
    async with db.async_session_factory() as session:
        session.add(
            SkillModel(id=skill_id, name=root, description="fixture", required_tools=["retrieval", "search_web"])
        )
        await session.execute(
            text("""
            INSERT INTO knowledge_bases (id, name, description, config)
            VALUES (:id, :name, 'Requirement fixture', '{}'::jsonb)
        """),
            {"id": kb_id, "name": root},
        )
        await session.commit()
    await db.assign_tool_to_agent(root, await tool_id(db, "search_web"))
    await attach_agent_resource_with_required_tools(db, root, resource_type="knowledge_base", resource_id=str(kb_id))
    await attach_agent_resource_with_required_tools(db, root, resource_type="skill", resource_id=str(skill_id))
    rows = await assignments(db, root)
    assert rows["retrieval"].config["_required_by"] == ["Knowledge bases", f"Skill: {root}"]
    async with db.async_session_factory() as session:
        await db.replace_agent_assignments_in_session(session, root, kb_ids=[])
        await session.commit()
    rows = await assignments(db, root)
    assert rows["retrieval"].is_active is True
    assert rows["retrieval"].config["_required_by"] == [f"Skill: {root}"]
    assert rows["read_kb_document"].is_active is True
    assert rows["read_kb_document"].config["_required_by"] == ["Tool: retrieval"]
    # Echoing the old effective catalog on the same save must not pin implicit tools.
    async with db.async_session_factory() as session:
        await db.replace_agent_assignments_in_session(
            session, root, skill_ids=[], tool_ids=[await tool_id(db, name) for name in rows]
        )
        await session.commit()
    rows = await assignments(db, root)
    assert "retrieval" not in rows
    assert "read_kb_document" not in rows
    assert "load_skill" not in rows
    assert rows["search_web"].is_active is True
    assert rows["search_web"].assignment_source == "user"


async def test_artifact_loader_is_managed_and_removed_with_the_last_artifact(state):
    db, root, _ = state
    artifact_id = uuid4()
    async with db.async_session_factory() as session:
        session.add(ArtifactModel(id=artifact_id, name=root, label="Fixture", description="fixture"))
        await session.commit()
    await attach_agent_resource_with_required_tools(db, root, resource_type="artifact", resource_id=str(artifact_id))
    rows = await assignments(db, root)
    assert rows["load_artifact_spec"].assignment_source == "system_default"
    assert rows["load_artifact_spec"].config["_required_by"] == ["Artifacts"]
    async with db.async_session_factory() as session:
        await db.replace_agent_assignments_in_session(session, root, artifact_ids=[])
        await session.commit()
    assert "load_artifact_spec" not in await assignments(db, root)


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
            "get_cached_result",
            "search_current_conversation",
            "search_past_conversations",
            "read_conversation",
            "read_attachment",
            "search_attachments",
            "get_mention_context",
        }
        for tools in requirements.values()
    )


async def test_planning_is_optional_and_its_updater_follows_assignment_lifecycle(state):
    db, root, _ = state
    await sync_agent_tool_requirements(db, agent_ids=[root])
    assert "planning" not in await assignments(db, root)
    assert "update_plan" not in await assignments(db, root)
    await db.assign_tool_to_agent(root, await tool_id(db, "planning"))
    updater = (await assignments(db, root))["update_plan"]
    assert updater.is_active is True
    assert updater.config["_required_by"] == ["Artifact: draft_plan", "Skill: planning", "Tool: planning"]
    with pytest.raises(RequiredToolError, match="Tool: planning"):
        await db.unassign_tool_from_agent(root, await tool_id(db, "update_plan"))
    await db.unassign_tool_from_agent(root, await tool_id(db, "planning"))
    assert "update_plan" not in await assignments(db, root)
    await db.assign_tool_to_agent(root, await tool_id(db, "update_plan"))
    await db.assign_tool_to_agent(root, await tool_id(db, "planning"))
    # An explicitly selected updater includes the plan artifact, whose producer is the planning tool.
    with pytest.raises(RequiredToolError, match="Artifact: draft_plan"):
        await db.unassign_tool_from_agent(root, await tool_id(db, "planning"))
    rows = await assignments(db, root)
    assert rows["planning"].is_active is True
    assert rows["update_plan"].assignment_source == "user"


async def test_skill_tool_requirements_expand_companions_and_remove_the_whole_implicit_chain(state):
    db, root, _ = state
    skill_id = str(uuid4())
    async with db.async_session_factory() as session:
        await session.execute(
            text("""INSERT INTO skills (id, name, description, required_tools, is_active)
                    VALUES (CAST(:id AS uuid), :name, 'Planning workflow', '["planning"]', true)"""),
            {"id": skill_id, "name": root},
        )
        await session.commit()
    await db.assign_skill(root, skill_id)
    rows = await assignments(db, root)
    assert rows["planning"].is_active is True
    assert rows["update_plan"].is_active is True
    assert rows["update_plan"].config["_required_by"] == ["Artifact: draft_plan", "Skill: planning", "Tool: planning"]
    await db.unassign_skill(root, skill_id)
    rows = await assignments(db, root)
    assert {"planning", "update_plan", "load_skill"}.isdisjoint(rows)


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
            await db.unassign_tool_from_agent(managed[0], search_id)
            await db.assign_tool_to_agent(explicit, search_id)
            for agent_id in agent_ids:
                await db.assign_skill(agent_id, str(skill_id))
            await db.assign_skill(shared, str(shared_id))
            if inactive:
                async with db.async_session_factory() as session:
                    await session.execute(
                        text("UPDATE agents SET is_active=false WHERE id=ANY(:ids)"), {"ids": agent_ids}
                    )
                    await session.commit()
            statements = []

            def record(_conn, _cursor, statement, _parameters, _context, _many, statements=statements):
                statements.append(statement)

            event.listen(db.engine.sync_engine, "before_cursor_execute", record)
            try:
                assert await db.delete_db_skill(str(skill_id)) is True
            finally:
                event.remove(db.engine.sync_engine, "before_cursor_execute", record)
            counts.append(len(statements))
            if inactive:
                async with db.async_session_factory() as session:
                    await session.execute(
                        text("UPDATE agents SET is_active=true WHERE id=ANY(:ids)"), {"ids": agent_ids}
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
                await db.assign_skill(managed[0], str(skill_id))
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
async def test_artifact_archive_restore_converges_shared_owners_and_rolls_back_missing_loader(
    state, monkeypatch, inactive
):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.api_errors import ApiError, api_error_handler
    from app.endpoints import artifact_types
    from app.middleware.auth0_middleware import get_current_user
    from tests.fixtures.principals import authenticated_principal_fixture

    db, root, explicit = state
    principal = authenticated_principal_fixture(
        user_id="dev|local-dev-user", email="admin@example.com", tenant_name=os.environ["TENANT"]
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(artifact_types.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: principal

    async def database():
        return db

    monkeypatch.setattr(artifact_types, "get_database", database)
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
            await db.assign_artifact(agent_id, str(artifact_id))
        await db.assign_artifact(root, str(other_id))
        await db.assign_tool_to_agent(explicit, loader_id)
        if inactive:
            await db.update_agent(root, {"is_active": False})
            await db.update_agent(explicit, {"is_active": False})
        assert await db.archive_db_artifact(str(artifact_id), artifact_name) is True
        assert (await assignments(db, root))["load_artifact_spec"].is_active is True
        assert await db.archive_db_artifact(str(artifact_id), artifact_name) is False
        assert await db.archive_db_artifact(str(other_id), other_name) is True
        assert "load_artifact_spec" not in await assignments(db, root)
        if inactive:
            await db.update_agent(root, {"is_active": True})
            await db.update_agent(explicit, {"is_active": True})
        await require_active_agent_tools(db, root, ["get_cached_result"])
        assert (await assignments(db, explicit))["load_artifact_spec"].assignment_source == "user"
        assert set(await db.get_artifacts(root)) == {str(artifact_id), str(other_id)}
        with pytest.raises(AgentToolAuthorityError, match="load_artifact_spec"):
            await require_active_agent_tools(db, root, ["load_artifact_spec"])
        with pytest.raises(ValueError, match="Artifact ids not found or inactive"):
            await db.assign_artifact(root, str(artifact_id))
        assert (await db.restore_db_artifact(str(artifact_id)))["is_active"] is True
        assert (await assignments(db, root))["load_artifact_spec"].config[REQUIREMENT_CONFIG_KEY] is True
        await require_active_agent_tools(db, root, ["load_artifact_spec"])
        assert await db.archive_db_artifact(str(artifact_id), artifact_name) is True
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE tools SET is_active=false WHERE id=CAST(:id AS uuid)"), {"id": loader_id}
            )
            await session.commit()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/api/v1/artifact-types/{artifact_id}/restore")
        assert response.status_code == 409
        assert response.json() == {
            "code": "required_tool_conflict",
            "message": "Required tools are missing or disabled: load_artifact_spec",
            "details": None,
        }
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    text("SELECT is_active FROM artifacts WHERE id=CAST(:id AS uuid)"), {"id": str(artifact_id)}
                )
                is False
            )
        assert "load_artifact_spec" not in await assignments(db, root)
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE tools SET is_active=true WHERE id=CAST(:id AS uuid)"), {"id": loader_id})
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
            if kind == "skill":
                await db.assign_skill(root, str(resource_id), session=writer)
                remove = db.delete_db_skill(str(resource_id))
            else:
                await db.replace_agent_assignments_in_session(writer, root, artifact_ids=[str(resource_id)])
                remove = db.archive_db_artifact(str(resource_id), root)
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
                    text("INSERT INTO agent_skills(agent_id,skill_id,is_active) VALUES (:a,:s,false)"),
                    {"a": opted_out, "s": skill_id},
                )
                await session.execute(
                    text(
                        "INSERT INTO agent_artifacts(agent_id,artifact_id,is_active,assignment_source) "
                        "VALUES (:a,:r,false,'user')"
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
                assert await db.assign_default_resources_if_absent(**bindings) == (count, count)
            finally:
                event.remove(db.engine.sync_engine, "before_cursor_execute", record)
            counts.append(len(statements))
            assert await db.assign_default_resources_if_absent(**bindings) == (0, 0)
            assert await db.get_skills_by_agent_ids(all_agents) == {
                key: [str(skill_id)] if key != opted_out else [] for key in all_agents
            }
            assert await db.get_artifacts_by_agent_ids(all_agents) == {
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
        (lambda resource_id, available: db.update_db_skill(resource_id, available=available))
        if kind == "skill"
        else db.set_db_artifact_available
    )
    assign = db.assign_skill if kind == "skill" else db.assign_artifact
    get = db.get_skills if kind == "skill" else db.get_artifacts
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
        await db.assign_tool_to_agent(explicit, await tool_id(db, tool))
        if inactive:
            await db.update_agent(root, {"is_active": False})
            await db.update_agent(explicit, {"is_active": False})
            async with db.async_session_factory() as session:
                assert root not in await get_agent_tool_requirements(session)
                requested = await get_agent_tool_requirements(session, [root])
                assert "get_cached_result" in requested[root]
        await toggle(str(ids[0]), False)
        assert (await assignments(db, root))[tool].is_active
        await toggle(str(ids[1]), False)
        assert tool not in await assignments(db, root)
        if inactive:
            await db.update_agent(root, {"is_active": True})
            await db.update_agent(explicit, {"is_active": True})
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
    for count in (1, 20):
        skill_id = str(uuid4())
        name = f"{root}-edit-{count}"
        agents = [str(uuid4()) for _ in range(count)]
        try:
            async with db.async_session_factory() as session:
                session.add_all(Agent(id=key, name=f"{name}-{key}") for key in agents)
                session.add(SkillModel(id=skill_id, name=name, description="atomic", body="old"))
                await session.commit()
            for agent in agents:
                await db.assign_skill(agent, skill_id)
            statements = []

            def record(_conn, _cursor, statement, _parameters, _context, _many, statements=statements):
                statements.append(statement)

            event.listen(db.engine.sync_engine, "before_cursor_execute", record)
            try:
                if writer == "update":
                    await db.update_db_skill(skill_id, body="new", required_tools=["search_web"])
                else:
                    await db.upsert_db_skill(
                        id=skill_id, name=name, description="atomic", body="new", required_tools=["search_web"]
                    )
            finally:
                event.remove(db.engine.sync_engine, "before_cursor_execute", record)
            counts.append(len(statements))
            for agent in agents:
                assert (await assignments(db, agent))["search_web"].config[REQUIREMENT_CONFIG_KEY] is True
            await db.update_db_skill(skill_id, required_tools=[])
            for agent in agents:
                assert "search_web" not in await assignments(db, agent)
        finally:
            async with db.async_session_factory() as session:
                await session.execute(text("DELETE FROM agents WHERE id=ANY(:ids)"), {"ids": agents})
                await session.execute(text("DELETE FROM skills WHERE id=CAST(:id AS uuid)"), {"id": skill_id})
                await session.commit()
    assert counts[0] == counts[1]


async def test_requirement_edit_waits_for_new_creator_and_reconciles_its_committed_owner(state):
    """A tool attaching a playbook cannot retain the playbook's old prerequisites."""
    import asyncio

    db, root, _ = state
    async with db.async_session_factory() as session:
        row = (await session.execute(text("SELECT id::text, required_tools FROM skills WHERE name='planning'"))).one()
    requested, pids = asyncio.Event(), []

    def observe(connection, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("SELECT name, revision FROM skills") and "FOR UPDATE" in statement:
            pids.append(connection.connection.driver_connection.get_server_pid())
            requested.set()

    event.listen(db.engine.sync_engine, "before_cursor_execute", observe)
    task = None
    try:
        async with db.async_session_factory() as writer:
            await db.assign_tool_to_agent(root, await tool_id(db, "planning"), session=writer)
            task = asyncio.create_task(db.update_db_skill(row.id, required_tools=[*row.required_tools, "search_web"]))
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
        await db.update_db_skill(row.id, required_tools=row.required_tools)


async def test_requirement_edits_serialize_new_indirect_consumer_before_dependency_edit(state, monkeypatch):
    """An edit introducing a producer is itself a new consumer of its playbook."""
    import asyncio

    import framework.database._catalog_mixin as catalog

    db, root, _ = state
    custom = await db.create_db_skill(name=root, description="edit race", body="", created_by_user_id=None)
    await db.assign_skill(root, custom["id"])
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

    first = asyncio.create_task(db.update_db_skill(custom["id"], required_tools=["planning"]))
    second = None
    try:
        await asyncio.wait_for(converged.wait(), timeout=5)
        event.listen(db.engine.sync_engine, "before_cursor_execute", observe)
        second = asyncio.create_task(
            db.update_db_skill(planning.id, required_tools=[*planning.required_tools, "search_web"])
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
        await db.update_db_skill(planning.id, required_tools=planning.required_tools)


async def test_deleted_indirect_playbook_releases_tools_and_seed_restoration_converges(state):
    db, root, _ = state
    planning = await db.get_db_skill(name="planning", include_disabled=True)
    assert planning is not None
    try:
        await db.update_db_skill(planning["id"], required_tools=[*planning["required_tools"], "search_web"])
        await db.assign_tool_to_agent(root, await tool_id(db, "planning"))
        assert "search_web" in await assignments(db, root)
        assert await db.delete_db_skill(planning["id"])
        rows = await assignments(db, root)
        assert rows["planning"].assignment_source == "user"
        assert "search_web" not in rows
        await db.upsert_db_skill(
            id=planning["id"],
            name="planning",
            description=planning["description"],
            body=planning["body"],
            required_tools=[*planning["required_tools"], "search_web"],
            is_system_skill=planning["is_system_skill"],
        )
        assert (await assignments(db, root))["search_web"].config[REQUIREMENT_CONFIG_KEY] is True
    finally:
        await db.upsert_db_skill(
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
        await db.upsert_db_artifact(id=artifact_id, name=name, **fields)
        await db.assign_artifact(root, artifact_id)
        assert "load_artifact_spec" in await assignments(db, root)
        assert await db.archive_db_artifact(artifact_id, name)
        assert "load_artifact_spec" not in await assignments(db, root)
        await db.upsert_db_artifact(id=artifact_id, name=name, **fields)
        assert (await assignments(db, root))["load_artifact_spec"].config[REQUIREMENT_CONFIG_KEY] is True
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM artifacts WHERE id=CAST(:id AS uuid)"), {"id": artifact_id})
            await session.commit()


async def test_partial_resource_edit_does_not_relock_preserved_tool_graph_after_agent_lock(state, monkeypatch):
    """A partial settings edit and an existing producer's playbook edit converge without deadlock."""
    import asyncio

    import framework.database._catalog_mixin as catalog

    db, root, _ = state
    skill = await db.create_db_skill(name=root, description="partial edit", body="", created_by_user_id=None)
    await db.assign_tool_to_agent(root, await tool_id(db, "planning"))
    planning = await db.get_db_skill(name="planning", include_disabled=True)
    locked, partial_ready = asyncio.Event(), asyncio.Event()
    real_locker = catalog.lock_catalog_resource_assignments
    real_update = db.update_agent_configuration_in_session

    async def pause_metadata(session, **kwargs):
        if kwargs.get("tool_names") == ["search_web"]:
            locked.set()
            await partial_ready.wait()
        await real_locker(session, **kwargs)

    async def release_metadata(*args, **kwargs):
        partial_ready.set()
        return await real_update(*args, **kwargs)

    monkeypatch.setattr(catalog, "lock_catalog_resource_assignments", pause_metadata)
    monkeypatch.setattr(db, "update_agent_configuration_in_session", release_metadata)
    writer = asyncio.create_task(db.update_db_skill(planning["id"], required_tools=["search_web"]))
    partial = None
    try:
        await asyncio.wait_for(locked.wait(), timeout=5)
        partial = asyncio.create_task(SubAgentService.update_sub_agent(root, {"skill_ids": [skill["id"]]}))
        await asyncio.wait_for(asyncio.gather(writer, partial), timeout=10)
        rows = await assignments(db, root)
        assert rows["planning"].assignment_source == "user"
        assert rows["search_web"].config[REQUIREMENT_CONFIG_KEY] is True
        assert await db.get_skills(root) == [skill["id"]]
    finally:
        partial_ready.set()
        for task in (writer, partial):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        await db.update_db_skill(planning["id"], required_tools=planning["required_tools"])


async def test_edit_settings_resource_callable_preserves_choices_and_rolls_back_conflicts(state, monkeypatch):
    from framework.exceptions import ToolError
    from framework.tools.runtime_context import build_tool_runtime_context
    from tools.settings import edit_settings as settings

    db, root, _ = state

    async def database():
        return db

    monkeypatch.setattr(settings, "get_database", database)
    monkeypatch.setattr("framework.services.admin_audit_log_service.get_database", database)
    monkeypatch.setattr(settings, "get_is_tenant_admin", lambda: True)
    runtime = build_tool_runtime_context(
        call_id="resource-settings", tenant_id=os.environ["TENANT"], user_id=str(uuid4()), agent_id=root
    )
    skill = await db.create_db_skill(
        name=root, description="settings", body="", required_tools=["search_web"], created_by_user_id=None
    )
    async with db.async_session_factory() as session:
        await session.execute(text("UPDATE agents SET is_system_agent=false WHERE id=:id"), {"id": root})
        await session.commit()
    search = await tool_id(db, "search_web")
    planner = await tool_id(db, "planning")
    await db.assign_tool_to_agent(root, planner, config={"independent": True})
    await db.assign_tool_to_agent(root, search)
    await db.unassign_tool_from_agent(root, search)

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
                            text("SELECT tool_id::text FROM agent_tools WHERE agent_id=:id AND is_active=true"),
                            {"id": root},
                        )
                    ).scalars()
                )

        result = await edit([skill["id"]], tool_ids=[planner])
        assert result.values[0].value == [skill["id"]]
        assert set(result.values[1].value) == await effective_ids()
        rows = await assignments(db, root)
        assert rows["planning"].assignment_source == "user"
        assert rows["planning"].config["independent"] is True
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
        before = (await db.get_agent(root)).description
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE tools SET is_active=false WHERE id=CAST(:id AS uuid)"), {"id": search})
            await session.commit()

        # A disabled required tool is a non-retryable invalid selection that names the tool.
        with pytest.raises(ToolError, match="Required tools are missing or disabled: search_web") as rejected:
            await edit([skill["id"]], description="must roll back")
        assert rejected.value.error_type == "INVALID_SETTING_VALUE"
        assert (await db.get_agent(root)).description == before
        assert await db.get_skills(root) == []
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    text("SELECT count(*) FROM admin_audit_events WHERE resource_id=:id"), {"id": root}
                )
                == 3
            )
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE tools SET is_active=true WHERE id=CAST(:id AS uuid)"), {"id": search})
            await session.execute(text("DELETE FROM admin_audit_events WHERE resource_id=:id"), {"id": root})
            await session.commit()


@pytest.mark.parametrize("kind", ["skill", "artifact", "tool-deleted", "tool-disabled", "skill-prerequisite-disabled"])
async def test_config_resource_invalidated_after_preread_preserves_status_and_rolls_back(state, monkeypatch, kind):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.endpoints import management
    from app.middleware.auth0_middleware import get_current_user
    from config.settings import settings
    from tests.fixtures.principals import authenticated_principal_fixture

    db, root, _ = state
    resource_id = str(uuid4())
    resource_kind = kind.split("-")[0]
    if resource_kind == "skill":
        model = SkillModel(
            id=resource_id,
            name=root,
            description="invalidated during save",
            required_tools=["search_web"] if kind == "skill-prerequisite-disabled" else [],
        )
    elif resource_kind == "artifact":
        model = ArtifactModel(id=resource_id, name=root, label="Deleted", description="invalidated during save")
    else:
        model = ToolModel(
            id=resource_id, name=root, description="invalidated during save", source="custom", is_active=True
        )
    async with db.async_session_factory() as session:
        await session.execute(text("UPDATE agents SET is_system_agent=false WHERE id=:id"), {"id": root})
        session.add(model)
        await session.commit()
    await db.assign_tool_to_agent(root, await tool_id(db, "planning"))
    before = (await db.get_agent(root)).description
    before_tools = await assignments(db, root)
    validator_name = f"validate_{resource_kind}_ids"
    real_validate = getattr(management, validator_name)
    real_write = db.update_agent_configuration_in_session
    writes = []

    async def invalidate_after_read(db, ids, **kwargs):
        result = await real_validate(db, ids, **kwargs)
        if kind == "skill-prerequisite-disabled":
            async with db.async_session_factory() as session:
                await session.execute(text("UPDATE tools SET is_active=false WHERE name='search_web'"))
                await session.commit()
        elif kind == "skill":
            await db.delete_db_skill(resource_id)
        elif kind == "artifact":
            await db.archive_db_artifact(resource_id, root)
        else:
            async with db.async_session_factory() as session:
                mutation = "DELETE FROM tools" if kind == "tool-deleted" else "UPDATE tools SET is_active=false"
                await session.execute(text(mutation + " WHERE id=CAST(:id AS uuid)"), {"id": resource_id})
                await session.commit()
        return result

    async def observe_write(*args, **kwargs):
        writes.append(kwargs)
        return await real_write(*args, **kwargs)

    async def database():
        return db

    monkeypatch.setattr(management, "get_database", database)
    monkeypatch.setattr(management, validator_name, invalidate_after_read)
    monkeypatch.setattr(db, "update_agent_configuration_in_session", observe_write)
    monkeypatch.setattr("framework.services.agent_catalog_service.get_database", database)
    monkeypatch.setattr(settings, "DEV_AUTH_BYPASS", True)
    principal = authenticated_principal_fixture(
        user_id="dev|local-dev-user", tenant_name=os.environ["TENANT"], token_scopes=("agentflow:admin",)
    )
    app = FastAPI()
    app.include_router(management.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: principal
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.patch(
                f"/api/v1/agent/{root}/config",
                json={"description": "must not persist", f"{resource_kind}_ids": [resource_id]},
            )
        conflict = kind == "skill-prerequisite-disabled"
        assert response.status_code == (409 if conflict else 422)
        detail = (
            "Required tools are missing or disabled: search_web"
            if conflict
            else f"{resource_kind.title()} ids not found or inactive: {resource_id}"
        )
        assert response.json() == {"detail": detail}
        assert (await db.get_agent(root)).description == before
        assert await assignments(db, root) == before_tools
        assert await db.get_skills(root) == []
        assert await db.get_artifacts(root) == []
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    text("SELECT count(*) FROM admin_audit_events WHERE resource_id=:id"), {"id": root}
                )
                == 0
            )
        if resource_kind == "tool" or conflict:
            assert len(writes) == 1  # Rejected by the actual writer after the public preread succeeded.
    finally:
        if kind == "skill-prerequisite-disabled":
            async with db.async_session_factory() as session:
                await session.execute(text("UPDATE tools SET is_active=true WHERE name='search_web'"))
                await session.commit()
        if resource_kind == "tool":
            async with db.async_session_factory() as session:
                await session.execute(text("DELETE FROM tools WHERE id=CAST(:id AS uuid)"), {"id": resource_id})
                await session.commit()


async def test_assigned_skill_refresh_retains_paused_roots_and_never_revives_removed_assignments(state, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.api_errors import ApiError, api_error_handler
    from app.endpoints import agent_assignment_routes, skills
    from app.middleware.auth0_middleware import get_current_user
    from config.settings import settings
    from tests.fixtures.principals import authenticated_principal_fixture

    db, root, _ = state
    await db.update_agent(root, {"is_system_agent": False})
    skill = await db.create_db_skill(
        name=root, description="paused registration", body="", required_tools=["search_web"], created_by_user_id=None
    )
    await db.assign_skill(root, skill["id"])
    await db.update_db_skill(skill["id"], available=False)
    admin = authenticated_principal_fixture(
        user_id="dev|local-dev-user", tenant_name=os.environ["TENANT"], token_scopes=("agentflow:admin",)
    )
    ordinary = authenticated_principal_fixture(user_id="ordinary-user", tenant_name=os.environ["TENANT"])
    monkeypatch.setattr(settings, "DEV_AUTH_BYPASS", True)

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
        await db.unassign_skill(root, skill["id"])
        for available in (False, True):
            await db.update_db_skill(skill["id"], available=available)
            assert (await client.get(path)).json() == []
            assert (await client.get(path, params={"include_unavailable": "true"})).json() == []
        assert await db.get_skills(root) == []
        assert "search_web" not in await assignments(db, root)


async def test_single_removal_of_an_included_playbook_conflicts_and_full_saves_keep_artifact_provenance(state):
    db, root, _ = state
    async with db.async_session_factory() as session:
        planning_skill_id = await session.scalar(text("SELECT id::text FROM skills WHERE name = 'planning'"))
    await db.assign_tool_to_agent(root, await tool_id(db, "planning"))
    await db.assign_skill(root, planning_skill_id)

    # The planning tool still includes its playbook, so removing only the explicit skill is refused atomically.
    with pytest.raises(RequiredResourceError, match="tool 'planning'"):
        await db.unassign_skill(root, planning_skill_id)
    assert planning_skill_id in await db.get_skills(root)

    # The explicit playbook requires the planning tool as well, so the pair is removed by one full save.
    with pytest.raises(RequiredToolError, match="Skill: planning"):
        await db.unassign_tool_from_agent(root, await tool_id(db, "planning"))
    async with db.async_session_factory() as session:
        await db.replace_agent_assignments_in_session(session, root, tool_ids=[], skill_ids=[])
        await session.commit()
    assert planning_skill_id not in await db.get_skills(root)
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
                "INSERT INTO agent_artifacts (agent_id, artifact_id, is_active, assignment_source) "
                "VALUES (:agent_id, CAST(:artifact_id AS uuid), true, 'system_default')"
            ),
            {"agent_id": root, "artifact_id": str(retained_id)},
        )
        await session.commit()
    try:
        async with db.async_session_factory() as session:
            await db.replace_agent_assignments_in_session(session, root, artifact_ids=[str(retained_id), str(added_id)])
            await session.commit()
        async with db.async_session_factory() as session:
            sources = dict(
                (
                    await session.execute(
                        text(
                            "SELECT artifact_id::text, assignment_source FROM agent_artifacts "
                            "WHERE agent_id = :agent_id AND is_active = true"
                        ),
                        {"agent_id": root},
                    )
                ).all()
            )
        assert sources == {str(retained_id): "system_default", str(added_id): "user"}
    finally:
        async with db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM artifacts WHERE id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": [str(retained_id), str(added_id)]},
            )
            await session.commit()
