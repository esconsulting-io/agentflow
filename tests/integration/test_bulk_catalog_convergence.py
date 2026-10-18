"""Convergence scales by chunk, preserves tenant decisions, and is atomic."""

import asyncio
import math
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from framework.artifacts.defaults import ArtifactDefault
from framework.bootstrap.resource_catalog import sync_resource_defaults
from framework.database.connection import get_database
from framework.database.migration_models import Agent, SkillModel
from framework.registry import TenantToolState, tool_registry
from framework.skills.defaults import SkillDefault
from framework.tools.tool import Tool

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_bulk_resources_are_bounded_unchanged_and_preserve_collisions(processing_tenant):
    db = await get_database()
    skills = [
        SkillDefault(str(uuid4()), f"bulk-skill-{i}", "Skill", "Body", [], files={"guide.md": "Guide"})
        for i in range(300)
    ]
    artifacts = [ArtifactDefault(f"bulk-artifact-{i}", "Artifact", "Body", "Artifact", "book") for i in range(300)]
    statements = []

    def query(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", query)
    try:
        for count in (1, 10, 300):
            statements.clear()
            assert await sync_resource_defaults(db, skills[:count], artifacts[:count], {}) == (
                skills[:count],
                artifacts[:count],
            )
            assert len(statements) == 4 + 3 * math.ceil(count / 256)
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE skills SET enabled = false WHERE id = :id"), {"id": skills[0].id})
            await session.execute(
                text("UPDATE artifacts SET available = false WHERE id = :id"), {"id": artifacts[0].id}
            )
            session.add(SkillModel(id=uuid4(), name="tenant-collision", description="Tenant", body="Owned"))
            await session.commit()
            before = (
                await session.execute(text("SELECT id, updated_at FROM skills WHERE id = :id"), {"id": skills[0].id})
            ).one()
        collision = SkillDefault(str(uuid4()), "tenant-collision", "System", "Replace", [])
        accepted, _ = await sync_resource_defaults(db, [*skills, collision], artifacts, {})
        assert collision not in accepted
        async with db.async_session_factory() as session:
            assert (
                await session.execute(text("SELECT id, updated_at FROM skills WHERE id = :id"), {"id": skills[0].id})
            ).one() == before
            assert (
                await session.scalar(text("SELECT enabled FROM skills WHERE id = :id"), {"id": skills[0].id}) is False
            )
            assert (
                await session.scalar(text("SELECT available FROM artifacts WHERE id = :id"), {"id": artifacts[0].id})
                is False
            )
            assert await session.scalar(text("SELECT body FROM skills WHERE name = 'tenant-collision'")) == "Owned"
        skills[0].files = {}
        await sync_resource_defaults(db, skills[:1], [], {})
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    text("SELECT count(*) FROM skill_files WHERE skill_id = :id"), {"id": skills[0].id}
                )
                == 0
            )
        doomed = SkillDefault(str(uuid4()), "rollback-skill", "Skill", "Body", [], files={"guide.md": "Guide"})

        def fail_files(_conn, _cursor, statement, _params, _context, _many):
            if "INSERT INTO skill_files" in statement:
                raise RuntimeError("Injected support-file failure")

        event.listen(db.engine.sync_engine, "before_cursor_execute", fail_files)
        try:
            with pytest.raises(RuntimeError, match="support-file failure"):
                await sync_resource_defaults(db, [doomed], [], {})
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", fail_files)
        async with db.async_session_factory() as session:
            assert await session.scalar(text("SELECT count(*) FROM skills WHERE id = :id"), {"id": doomed.id}) == 0
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", query)
        async with db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM skills WHERE name LIKE 'bulk-skill-%' OR name = 'tenant-collision'")
            )
            await session.execute(text("DELETE FROM artifacts WHERE name LIKE 'bulk-artifact-%'"))
            await session.commit()


async def test_concurrent_same_name_tenant_create_skips_only_the_colliding_default(processing_tenant):
    db = await get_database()
    accepted_default = SkillDefault(str(uuid4()), "race-accepted", "System", "Body", [], files={"guide.md": "Guide"})
    colliding_default = SkillDefault(str(uuid4()), "race-collision", "System", "Body", [], files={"guide.md": "Guide"})
    # A tenant POST /skills for the same name is in flight: invisible to the
    # converger's name check, then committed while its insert waits on the index.
    # The factory is only guaranteed to return a context manager (the tenant
    # registry installs a managed one), so enter it instead of using it bare.
    tenant_scope = db.async_session_factory()
    tenant = await tenant_scope.__aenter__()
    await tenant.execute(
        text("INSERT INTO skills (id, name, description, body) VALUES (:id, 'race-collision', 'Tenant', 'Owned')"),
        {"id": str(uuid4())},
    )

    async def commit_later():
        await asyncio.sleep(0.5)
        await tenant.commit()
        await tenant_scope.__aexit__(None, None, None)

    committer = asyncio.create_task(commit_later())
    try:
        accepted, _ = await sync_resource_defaults(db, [accepted_default, colliding_default], [], {})
        assert accepted == [accepted_default]
        async with db.async_session_factory() as session:
            rows = (
                await session.execute(text("SELECT name, body FROM skills WHERE name LIKE 'race-%' ORDER BY name"))
            ).all()
            assert [tuple(row) for row in rows] == [("race-accepted", "Body"), ("race-collision", "Owned")]
            assert (
                await session.scalar(
                    text("SELECT count(*) FROM skill_files WHERE skill_id = :id"), {"id": accepted_default.id}
                )
                == 1
            )
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        await committer
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM skills WHERE name LIKE 'race-%'"))
            await session.commit()


async def test_bulk_tool_defaults_are_bounded_and_preserve_user_opt_out(processing_tenant, monkeypatch):
    from types import SimpleNamespace

    db = await get_database()
    agent_id = str(uuid4())
    tools = {f"bulk-tool-{i}": Tool(name=f"bulk-tool-{i}", description="Bulk", func=lambda: None) for i in range(300)}
    monkeypatch.setattr(
        "framework.tools.discovery.import_tool_modules", lambda *_args, **_kwargs: SimpleNamespace(failed_modules={})
    )
    # Migrations can seed system tools. Retire those against the controlled
    # empty catalog before measuring only this test's 300-tool bulk delta.
    monkeypatch.setattr(tool_registry, "_code_tool_snapshot", lambda: {})
    monkeypatch.setattr("agents.tool_defaults.SYSTEM_AGENT_TOOL_DEFAULTS", {})
    await TenantToolState().sync_system_tools_to_db(db)
    monkeypatch.setattr(tool_registry, "_code_tool_snapshot", lambda: tools)
    monkeypatch.setattr("agents.tool_defaults.SYSTEM_AGENT_TOOL_DEFAULTS", {"MainAgent": frozenset(tools)})
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name="MainAgent", is_system_agent=True))
        await session.commit()
    statements = []

    def query(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", query)
    try:
        state = TenantToolState()
        assert await state.sync_system_tools_to_db(db) == 600
        assert len(statements) == 6 + 2 * math.ceil(len(tools) / 256)
        statements.clear()
        assert await state.sync_system_tools_to_db(db) == 0
        assert len(statements) == 10
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "UPDATE agent_tools SET is_active = false, assignment_source = 'user' "
                    "WHERE agent_id = :id AND tool_id = (SELECT id FROM tools WHERE name = :name)"
                ),
                {"id": agent_id, "name": "bulk-tool-0"},
            )
            await session.commit()
        assert await state.sync_system_tools_to_db(db) == 0
        assert state.active_tool_assignment_count() == 299
        tools.clear()
        monkeypatch.setattr("agents.tool_defaults.SYSTEM_AGENT_TOOL_DEFAULTS", {})
        await state.sync_system_tools_to_db(db)
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(text("SELECT count(*) FROM tools WHERE name LIKE 'bulk-tool-%' AND is_active"))
                == 0
            )
            assert (
                await session.scalar(text("SELECT count(*) FROM agent_tools WHERE agent_id = :id"), {"id": agent_id})
                == 1
            )
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", query)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
            await session.execute(text("DELETE FROM tools WHERE name LIKE 'bulk-tool-%'"))
            await session.commit()
