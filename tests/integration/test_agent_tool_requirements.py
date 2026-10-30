"""Real PostgreSQL coverage for required grants, durable choices, and lifecycle cleanup."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from app.endpoints.management import _build_tool_info
from framework.database.connection import parse_database_url
from framework.database.migration_models import Agent, ArtifactModel, SkillModel
from framework.database.postgresql import PostgreSQLDatabase
from framework.services.agent_resource_tool_requirements import attach_agent_resource_with_required_tools
from framework.services.agent_tool_assignment_service import require_active_agent_tools
from framework.services.agent_tool_requirements import (
    REQUIREMENT_CONFIG_KEY,
    USER_DISABLED_CONFIG_KEY,
    RequiredToolError,
    get_agent_tool_requirements,
    sync_agent_tool_requirements,
)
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
        "read_file",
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
            "read_file",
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
    await db.unassign_tool_from_agent(root, await tool_id(db, "planning"))
    assert (await assignments(db, root))["update_plan"].assignment_source == "user"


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
