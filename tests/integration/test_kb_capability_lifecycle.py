"""PostgreSQL-backed KB capability ownership and runtime-authority tests."""

from __future__ import annotations

import importlib
import os
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import text

from app.endpoints.manifests import tools as manifest_tools
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.database.connection import close_database, get_database, set_current_tenant
from framework.database.migration_models import SkillModel
from framework.knowledge.kb_capabilities import (
    KB_CAPABILITY_CONFIG_KEY,
    KB_CAPABILITY_TOOL_NAMES,
    sync_knowledge_base_capability_assignments,
)
from framework.models.agent_models import AgentConfig
from framework.registry import tool_registry
from framework.services.agent_resource_tool_requirements import (
    attach_agent_resource_with_required_tools,
)
from framework.services.agent_tool_assignment_service import (
    AgentToolAuthorityError,
    get_active_agent_tool_assignments,
    require_active_agent_tools,
)
from framework.services.subagent_service import SubAgentService

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
        reason="DATABASE_URL or TENANT required",
    ),
]

TENANT = os.getenv("TENANT", "syncly")


@pytest.mark.parametrize("kb_first", [False, True])
async def test_skill_retrieval_requirement_survives_kb_detach_and_registry_reload(kb_first: bool) -> None:
    db = await get_database()
    state = await _create_lifecycle_agent(db)
    skill_id = str(uuid.uuid4())
    try:
        async with db.async_session_factory() as session:
            session.add(
                SkillModel(
                    id=uuid.UUID(skill_id),
                    name=f"retrieval-{skill_id}",
                    description="A skill independently requiring retrieval",
                    required_tools=["retrieval"],
                )
            )
            await session.commit()
        if kb_first:
            await db.assign_knowledge_base(state.agent_id, state.kb_id)
        await attach_agent_resource_with_required_tools(
            db,
            state.agent_id,
            resource_type="skill",
            resource_id=skill_id,
        )
        assignments = await get_active_agent_tool_assignments(db, [state.agent_id])
        assert "retrieval" in assignments[state.agent_id].tool_names
        if not kb_first:
            await db.assign_knowledge_base(state.agent_id, state.kb_id)
        await db.unassign_knowledge_base(state.agent_id, state.kb_id)
        await sync_knowledge_base_capability_assignments(db, agent_ids=[state.agent_id])
        async with db.async_session_factory() as session:
            row = (
                await session.execute(
                    text("""
                SELECT assignment_source, config FROM agent_tools
                WHERE agent_id = :agent_id AND tool_id = CAST(:tool_id AS uuid) AND is_active = true
            """),
                    {"agent_id": state.agent_id, "tool_id": state.retrieval_id},
                )
            ).one()
        assert row.assignment_source == "user"
        assert KB_CAPABILITY_CONFIG_KEY not in row.config
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    text("SELECT skill_id::text FROM agent_skills WHERE agent_id = :id AND is_active = true"),
                    {"id": state.agent_id},
                )
                == skill_id
            )
        registry = DatabaseBackedRegistry(cache_enabled=False)
        runtime_agent = await registry.get_agent_by_name(state.agent_name, use_cache=False)
        assert runtime_agent is not None
        assert "retrieval" in {entry["name"] for entry in manifest_tools(runtime_agent)}
    finally:
        await _delete_lifecycle_state(db, agent_id=state.agent_id, kb_id=state.kb_id)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM skills WHERE id = CAST(:id AS uuid)"), {"id": skill_id})
            await session.commit()


async def _create_lifecycle_agent(db):
    kb_id, tool_ids = await _create_lifecycle_kb_and_load_tools(db)
    retrieval_id = tool_ids["retrieval"]

    agent_id = f"kb-capability-test-{uuid.uuid4().hex}"
    agent_name = f"KB Capability Test {uuid.uuid4().hex}"
    await db.create_agent(
        AgentConfig(
            id=agent_id,
            name=agent_name,
            description="temporary integration-test agent",
            created_by_user_id="kb-capability-integration-test",
            is_system_agent=False,
        )
    )

    return SimpleNamespace(
        agent_id=agent_id,
        agent_name=agent_name,
        kb_id=kb_id,
        retrieval_id=retrieval_id,
        tool_ids=tool_ids,
    )


async def _insert_decorator_default(db, state) -> None:
    """Insert an unmarked system default after registry bootstrap has run."""
    async with db.async_session_factory() as session:
        await session.execute(
            text("""
                INSERT INTO agent_tools (agent_id, tool_id, config, is_active, assignment_source)
                VALUES (:agent_id, CAST(:tool_id AS uuid), '{"decorator":"default"}'::jsonb, true, 'system_default')
                ON CONFLICT (agent_id, tool_id) DO UPDATE SET
                    config = EXCLUDED.config,
                    is_active = true,
                    assignment_source = 'system_default'
            """),
            {"agent_id": state.agent_id, "tool_id": state.retrieval_id},
        )
        await session.commit()


async def _create_lifecycle_kb_and_load_tools(db):
    kb_id = str(uuid.uuid4())
    async with db.async_session_factory() as session:
        await session.execute(
            text("""
                INSERT INTO knowledge_bases (id, name, description, config)
                VALUES (CAST(:kb_id AS uuid), :name, 'KB capability lifecycle fixture', '{}'::jsonb)
            """),
            {"kb_id": kb_id, "name": f"kb-capability-{uuid.uuid4().hex}"},
        )
        tool_rows = (
            await session.execute(
                text("""
                    SELECT name, id::text AS id
                    FROM tools
                    WHERE is_active = true AND name = ANY(:tool_names)
                """),
                {"tool_names": list(KB_CAPABILITY_TOOL_NAMES)},
            )
        ).fetchall()
        await session.commit()
    tool_names = {row.name for row in tool_rows}
    assert tool_names == set(KB_CAPABILITY_TOOL_NAMES), (
        f"Tenant bootstrap must seed KB capability tools; found {sorted(tool_names)}"
    )
    return kb_id, {str(row.name): str(row.id) for row in tool_rows}


async def _delete_lifecycle_agent(db, agent_id: str) -> None:
    async with db.async_session_factory() as session:
        await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
        await session.commit()


async def _delete_lifecycle_state(db, *, agent_id: str, kb_id: str) -> None:
    async with db.async_session_factory() as session:
        await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
        await session.execute(
            text("DELETE FROM knowledge_bases WHERE id = CAST(:kb_id AS uuid)"),
            {"kb_id": kb_id},
        )
        await session.commit()


@pytest.fixture(autouse=True)
def _tenant_context():
    set_current_tenant(TENANT)
    try:
        yield
    finally:
        set_current_tenant(None)


@pytest.fixture(autouse=True)
async def _fresh_db_instance(_tenant_context):
    await close_database()
    for module in ("tools.internal.retrieval", "tools.basic.file_operations"):
        importlib.import_module(module)
    await tool_registry.ensure_system_tools_synced_to_db(await get_database())
    yield
    await close_database()


@pytest.fixture
async def lifecycle_state():
    db = await get_database()
    state = await _create_lifecycle_agent(db)
    try:
        yield db, state
    finally:
        await _delete_lifecycle_state(db, agent_id=state.agent_id, kb_id=state.kb_id)


async def _assignment_rows(db, agent_id: str):
    async with db.async_session_factory() as session:
        return (
            await session.execute(
                text("""
                    SELECT t.name, at.tool_id, at.is_active, at.assignment_source, at.config
                    FROM agent_tools at
                    JOIN tools t ON t.id = at.tool_id
                    WHERE at.agent_id = :agent_id AND t.name = ANY(:tool_names)
                    ORDER BY t.name
                """),
                {"agent_id": agent_id, "tool_names": list(KB_CAPABILITY_TOOL_NAMES)},
            )
        ).fetchall()


@pytest.mark.asyncio
async def test_real_owner_registry_manifest_direct_run_and_last_kb_lifecycle(lifecycle_state):
    db, state = lifecycle_state

    await db.assign_knowledge_base(state.agent_id, state.kb_id)
    rows = {row.name: row for row in await _assignment_rows(db, state.agent_id)}
    assert set(rows) == set(KB_CAPABILITY_TOOL_NAMES)
    assert all(row.is_active for row in rows.values())
    assert rows["retrieval"].config[KB_CAPABILITY_CONFIG_KEY] is True
    assert rows["read_kb_document"].config[KB_CAPABILITY_CONFIG_KEY] is True

    # Build through the real DB-backed registry, then project the exact
    # runtime catalog used by the manifest endpoint.
    registry = DatabaseBackedRegistry(cache_enabled=False)
    runtime_agent = await registry.get_agent_by_name(state.agent_name, use_cache=False)
    assert runtime_agent is not None
    manifest_names = {entry["name"] for entry in manifest_tools(runtime_agent)}
    assert manifest_names >= {"retrieval", "read_kb_document"}
    assert "list_knowledge_bases" not in manifest_names

    assignments = await get_active_agent_tool_assignments(db, [state.agent_id])
    assert set(assignments[state.agent_id].tool_names) >= set(KB_CAPABILITY_TOOL_NAMES)
    await require_active_agent_tools(db, state.agent_id, KB_CAPABILITY_TOOL_NAMES)

    # Removing the last active KB deletes the marker-owned bundle.
    await db.unassign_knowledge_base(state.agent_id, state.kb_id)
    rows = {row.name: row for row in await _assignment_rows(db, state.agent_id)}
    assert rows == {}

    # A decorator/default assignment is system-owned but not KB-owned. It is
    # deliberately present before the next convergence so last-KB removal
    # proves ownership transfer does not erase it.
    await _insert_decorator_default(db, state)
    await db.assign_knowledge_base(state.agent_id, state.kb_id)
    await db.unassign_knowledge_base(state.agent_id, state.kb_id)
    rows = {row.name: row for row in await _assignment_rows(db, state.agent_id)}
    assert rows["retrieval"].is_active is True
    assert rows["retrieval"].assignment_source == "system_default"
    assert rows["retrieval"].config == {"decorator": "default"}
    assert "list_knowledge_bases" not in rows
    assert "read_kb_document" not in rows

    # A later explicit user disable remains authoritative across another KB
    # convergence and last-KB removal.
    await db.assign_knowledge_base(state.agent_id, state.kb_id)
    async with db.async_session_factory() as session:
        await session.execute(
            text("""
                UPDATE agent_tools
                SET is_active = false,
                    assignment_source = 'user',
                    config = '{"disabled_reason":"user choice"}'::jsonb
                WHERE agent_id = :agent_id
                  AND tool_id = CAST(:tool_id AS uuid)
            """),
            {"agent_id": state.agent_id, "tool_id": state.retrieval_id},
        )
        await session.commit()
    await sync_knowledge_base_capability_assignments(db, agent_ids=[state.agent_id])

    rows = {row.name: row for row in await _assignment_rows(db, state.agent_id)}
    assert rows["retrieval"].is_active is False
    assert rows["retrieval"].assignment_source == "user"
    assert rows["retrieval"].config == {"disabled_reason": "user choice"}
    with pytest.raises(AgentToolAuthorityError):
        await require_active_agent_tools(db, state.agent_id, {"retrieval"})

    await db.unassign_knowledge_base(state.agent_id, state.kb_id)
    rows = {row.name: row for row in await _assignment_rows(db, state.agent_id)}
    assert rows["retrieval"].assignment_source == "user"
    assert rows["retrieval"].is_active is False
    assert "list_knowledge_bases" not in rows
    assert "read_kb_document" not in rows


@pytest.mark.asyncio
@pytest.mark.parametrize(("requested_tool_ids", "expected_preserve"), [(None, True), ([], False)])
async def test_tool_snapshots_preserve_kb_capability_lifecycle(
    lifecycle_state,
    requested_tool_ids: list[str] | None,
    expected_preserve: bool,
):
    db, state = lifecycle_state

    async with db.async_session_factory() as session:
        await db.update_agent_configuration_in_session(
            session,
            state.agent_id,
            {},
            tool_ids=requested_tool_ids,
            kb_ids=[state.kb_id],
            preserve_existing_tool_sources=expected_preserve,
        )
        await session.commit()

    rows = {row.name: row for row in await _assignment_rows(db, state.agent_id)}
    assert set(rows) == set(KB_CAPABILITY_TOOL_NAMES)
    assert all(row.assignment_source == "system_default" for row in rows.values())
    assert all(row.config[KB_CAPABILITY_CONFIG_KEY] is True for row in rows.values())

    # A later exact tool save includes the hydrated capability ids, but that
    # round-trip must not convert marker-owned rows into durable user choices.
    async with db.async_session_factory() as session:
        current_tool_ids = [str(row.tool_id) for row in await _assignment_rows(db, state.agent_id)]
        await db.update_agent_configuration_in_session(
            session,
            state.agent_id,
            {},
            tool_ids=current_tool_ids,
        )
        await session.commit()

    rows = {row.name: row for row in await _assignment_rows(db, state.agent_id)}
    assert all(row.assignment_source == "system_default" for row in rows.values())

    async with db.async_session_factory() as session:
        await db.update_agent_configuration_in_session(
            session,
            state.agent_id,
            {},
            tool_ids=requested_tool_ids,
            kb_ids=[],
            preserve_existing_tool_sources=expected_preserve,
        )
        await session.commit()

    assert await _assignment_rows(db, state.agent_id) == []


@pytest.mark.asyncio
async def test_explicit_kb_tool_removal_survives_save_and_registry_reload(lifecycle_state):
    db, state = lifecycle_state
    await db.replace_agent_tool_assignments(state.agent_id, list(state.tool_ids.values()))
    await db.assign_knowledge_base(state.agent_id, state.kb_id)

    async with db.async_session_factory() as session:
        await db.update_agent_configuration_in_session(session, state.agent_id, {}, tool_ids=[], kb_ids=[])
        await session.commit()
    await sync_knowledge_base_capability_assignments(db, agent_ids=[state.agent_id])

    rows = await _assignment_rows(db, state.agent_id)
    assert all(not row.is_active and row.assignment_source == "user" for row in rows)
    registry = DatabaseBackedRegistry(cache_enabled=False)
    runtime_agent = await registry.get_agent_by_name(state.agent_name, use_cache=False)
    assert runtime_agent is not None
    assert not {entry["name"] for entry in manifest_tools(runtime_agent)} & set(KB_CAPABILITY_TOOL_NAMES)


@pytest.mark.asyncio
async def test_resource_update_applies_new_kb_capability_tool_approval(lifecycle_state):
    db, state = lifecycle_state

    await SubAgentService.update_sub_agent(
        state.agent_id,
        {
            "kb_ids": [state.kb_id],
            "tool_approval_overrides": {state.retrieval_id: True},
        },
    )

    rows = {row.name: row for row in await _assignment_rows(db, state.agent_id)}
    assert rows["retrieval"].assignment_source == "system_default"
    assert rows["retrieval"].config == {
        KB_CAPABILITY_CONFIG_KEY: True,
        "require_approval": True,
    }

    await SubAgentService.update_sub_agent(state.agent_id, {"kb_ids": []})
    assert await _assignment_rows(db, state.agent_id) == []


@pytest.mark.asyncio
async def test_sub_agent_creation_keeps_kb_capability_tools_system_owned(lifecycle_state):
    db, state = lifecycle_state
    created = await SubAgentService.create_sub_agent(
        parent_agent_id=state.agent_id,
        user_id=state.agent_id,
        name=f"KB Capability Child {uuid.uuid4().hex}",
        description="temporary integration-test child agent",
        tool_ids=[],
        kb_ids=[state.kb_id],
        skill_ids=[],
        artifact_ids=[],
        guardrail_ids=[],
    )
    try:
        rows = {row.name: row for row in await _assignment_rows(db, created.id)}
        assert set(rows) == set(KB_CAPABILITY_TOOL_NAMES)
        assert all(row.assignment_source == "system_default" for row in rows.values())
        assert all(row.config[KB_CAPABILITY_CONFIG_KEY] is True for row in rows.values())
    finally:
        await _delete_lifecycle_agent(db, created.id)


@pytest.mark.asyncio
async def test_sub_agent_creation_applies_kb_capability_tool_approval(lifecycle_state):
    db, state = lifecycle_state
    created = await SubAgentService.create_sub_agent(
        parent_agent_id=state.agent_id,
        user_id=state.agent_id,
        name=f"KB Capability Approval Child {uuid.uuid4().hex}",
        description="temporary integration-test child agent",
        tool_ids=[],
        kb_ids=[state.kb_id],
        skill_ids=[],
        artifact_ids=[],
        guardrail_ids=[],
        tool_approval_overrides={state.retrieval_id: True},
    )
    try:
        rows = {row.name: row for row in await _assignment_rows(db, created.id)}
        assert rows["retrieval"].assignment_source == "system_default"
        assert rows["retrieval"].config == {
            KB_CAPABILITY_CONFIG_KEY: True,
            "require_approval": True,
        }
    finally:
        await _delete_lifecycle_agent(db, created.id)


@pytest.mark.asyncio
async def test_real_owner_convergence_rolls_back_with_kb_assignment(lifecycle_state):
    db, state = lifecycle_state

    with pytest.raises(RuntimeError, match="rollback owner transaction"):
        async with db.async_session_factory() as session:
            async with session.begin():
                await session.execute(
                    text("""
                        INSERT INTO agent_knowledge_bases (agent_id, knowledge_base_id, is_active)
                        VALUES (:agent_id, CAST(:kb_id AS uuid), true)
                        ON CONFLICT (agent_id, knowledge_base_id) DO UPDATE SET is_active = true
                    """),
                    {"agent_id": state.agent_id, "kb_id": state.kb_id},
                )
                await sync_knowledge_base_capability_assignments(
                    db,
                    agent_ids=[state.agent_id],
                    session=session,
                )
                raise RuntimeError("rollback owner transaction")

    async with db.async_session_factory() as session:
        kb_count = (
            await session.execute(
                text("""
                    SELECT count(*)
                    FROM agent_knowledge_bases
                    WHERE agent_id = :agent_id
                      AND knowledge_base_id = CAST(:kb_id AS uuid)
                      AND is_active = true
                """),
                {"agent_id": state.agent_id, "kb_id": state.kb_id},
            )
        ).scalar_one()
        marker_count = (
            await session.execute(
                text("""
                    SELECT count(*)
                    FROM agent_tools at
                    JOIN tools t ON t.id = at.tool_id
                    WHERE at.agent_id = :agent_id
                      AND t.name = ANY(:tool_names)
                      AND COALESCE(at.config, '{}'::jsonb)->>'_managed_by_kb_capability' = 'true'
                """),
                {"agent_id": state.agent_id, "tool_names": list(KB_CAPABILITY_TOOL_NAMES)},
            )
        ).scalar_one()
    assert kb_count == 0
    assert marker_count == 0
