"""Migration 0436 lets tenants whose saved skills or selections name ``update_plan`` bootstrap again."""

from __future__ import annotations

import importlib
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import func, text

from framework.bootstrap.tenant_bootstrap import TenantBootstrapError, bootstrap_tenant
from framework.database.connection import get_database
from framework.database.migration_models import Agent, SkillModel
from framework.runtime_resources.skills import list_runtime_skills
from framework.services.agent_tool_requirements import sync_agent_tool_requirements
from framework.tools.retired import retired_tool_error

pytestmark = [pytest.mark.integration, pytest.mark.database]

_MIGRATION = importlib.import_module("migrations.versions.0436_retire_update_plan")


async def test_update_plan_requirements_and_selections_move_to_the_artifact_editor(
    _legacy_lifecycle_database, processing_tenant: str, processing_tool_catalog: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saved skills requiring ``update_plan`` (including a tenant-owned ``planning`` skill) fail tenant bootstrap;
    after the upgrade each requires ``read_artifact`` and ``update_artifact`` once, authored data and unrelated rows
    are untouched, explicit selections carry over without overriding an explicit opt-out, a repeat upgrade changes
    nothing, and bootstrap converges and grants the editor tools."""
    db = await get_database()
    await bootstrap_tenant(db)
    suffix = uuid4().hex[:12]
    skill_agent = f"plan-skill-{suffix}"
    selecting_agent = f"plan-selection-{suffix}"
    opted_out_agent = f"plan-opt-out-{suffix}"
    saved = {
        "planning": (["planning", "update_plan"], True),
        f"retired-plan-{suffix}": (["search_web", "update_plan"], True),
        f"retired-existing-{suffix}": (["update_artifact", "update_plan", "search_web"], True),
        f"retired-inactive-{suffix}": (["update_plan"], False),
        f"unaffected-{suffix}": (["search_web"], True),
    }
    ids = {name: uuid4() for name in saved}
    async with db.async_session_factory() as session:
        # The system planning default is skipped while a tenant row owns its name.
        await session.execute(text("DELETE FROM skills WHERE name = 'planning'"))
        session.add_all(
            Agent(id=agent, name=agent, is_system_agent=False)
            for agent in (skill_agent, selecting_agent, opted_out_agent)
        )
        session.add_all(
            SkillModel(
                id=ids[name],
                name=name,
                description="Saved tenant workflow",
                body="Preserve this authored text mentioning update_plan.",
                frontmatter={"audience": "tenant authored"},
                required_tools=tools,
                created_by_user_id=f"user-{suffix}",
                archived_at=None if active else func.now(),
                available=active,
                revision=4,
            )
            for name, (tools, active) in saved.items()
        )
        await session.flush()
        for name, (_, active) in saved.items():
            if active:
                await session.execute(
                    text("INSERT INTO agent_skills (agent_id, skill_id, is_active) VALUES (:agent, :skill, true)"),
                    {"agent": skill_agent, "skill": ids[name]},
                )
        retired_tool_id = await session.scalar(
            text(
                "INSERT INTO tools (id, name, source, available) VALUES (gen_random_uuid(), 'update_plan', 'system', "
                "true) ON CONFLICT (name) DO UPDATE SET archived_at = NULL RETURNING id"
            )
        )
        for agent in (selecting_agent, opted_out_agent):
            await session.execute(
                text(
                    "INSERT INTO agent_tools (agent_id, tool_id, config, is_active, assignment_source) "
                    "VALUES (:agent, :tool, '{}'::jsonb, true, 'user')"
                ),
                {"agent": agent, "tool": retired_tool_id},
            )
        await session.execute(
            text(
                "INSERT INTO agent_tools (agent_id, tool_id, config, is_active, assignment_source) "
                "SELECT :agent, id, '{}'::jsonb, false, 'user' FROM tools "
                "WHERE name = 'read_artifact' AND source = 'system'"
            ),
            {"agent": opted_out_agent},
        )
        await session.commit()

    with pytest.raises(TenantBootstrapError, match="Required tools are missing or unavailable: update_plan"):
        await bootstrap_tenant(db)

    async def snapshots():
        async with db.async_session_factory() as session:
            rows = await session.execute(
                text("SELECT * FROM skills WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": list(ids.values())}
            )
            return {row["id"]: dict(row) for row in rows.mappings()}

    async def assignments(agent_id: str) -> dict[str, tuple[bool, str]]:
        async with db.async_session_factory() as session:
            rows = await session.execute(
                text(
                    "SELECT tool.name, grant_row.is_active, grant_row.assignment_source FROM agent_tools AS grant_row "
                    "JOIN tools AS tool ON tool.id = grant_row.tool_id WHERE grant_row.agent_id = :agent_id"
                ),
                {"agent_id": agent_id},
            )
            return {row.name: (row.is_active, row.assignment_source) for row in rows}

    async def upgrade():
        async with db.async_session_factory() as session:
            connection = await session.connection()

            def apply(sync_connection):
                monkeypatch.setattr(_MIGRATION, "op", Operations(MigrationContext.configure(sync_connection)))
                _MIGRATION.upgrade()

            await connection.run_sync(apply)
            await session.commit()

    before = await snapshots()
    await upgrade()
    after = await snapshots()
    expected = {
        "planning": ["planning", "read_artifact", "update_artifact"],
        f"retired-plan-{suffix}": ["search_web", "read_artifact", "update_artifact"],
        f"retired-existing-{suffix}": ["update_artifact", "search_web", "read_artifact"],
        f"retired-inactive-{suffix}": ["read_artifact", "update_artifact"],
    }
    changed = {"required_tools", "revision", "updated_at"}
    for name, tools in expected.items():
        skill_id = ids[name]
        assert {k: v for k, v in after[skill_id].items() if k not in changed} == {
            k: v for k, v in before[skill_id].items() if k not in changed
        }
        assert after[skill_id]["required_tools"] == tools
        assert after[skill_id]["revision"] == 5
    assert after[ids[f"unaffected-{suffix}"]] == before[ids[f"unaffected-{suffix}"]]
    assert await assignments(selecting_agent) == {
        "update_plan": (True, "user"),
        "read_artifact": (True, "user"),
        "update_artifact": (True, "user"),
    }
    assert await assignments(opted_out_agent) == {
        "update_plan": (True, "user"),
        "read_artifact": (False, "user"),
        "update_artifact": (True, "user"),
    }
    carried = {agent: await assignments(agent) for agent in (selecting_agent, opted_out_agent)}
    await upgrade()
    assert await snapshots() == after
    assert {agent: await assignments(agent) for agent in carried} == carried

    await bootstrap_tenant(db)
    await sync_agent_tool_requirements(db)
    granted = {name for name, (active, _) in (await assignments(skill_agent)).items() if active}
    assert {"planning", "read_artifact", "update_artifact", "search_web"} <= granted
    assert (await assignments(selecting_agent))["update_artifact"] == (True, "user")
    skills = {skill.name for skill in await list_runtime_skills(db=db, agent_id=skill_agent)}
    assert {name for name, (_, active) in saved.items() if active} <= skills
    async with db.async_session_factory() as session:
        assert await session.scalar(text("SELECT archived_at IS NOT NULL FROM tools WHERE name = 'update_plan'"))


async def test_upgrade_names_a_skill_the_replacement_would_push_past_the_requirement_limit(
    _legacy_lifecycle_database, processing_tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = await get_database()
    name = f"full-plan-{uuid4().hex[:12]}"
    required = [f"tool_{index}" for index in range(19)] + ["update_plan"]
    async with db.async_session_factory() as session:
        session.add(SkillModel(id=uuid4(), name=name, description="Saved tenant workflow", required_tools=required))
        await session.commit()
    async with db.async_session_factory() as session:
        connection = await session.connection()

        def apply(sync_connection):
            monkeypatch.setattr(_MIGRATION, "op", Operations(MigrationContext.configure(sync_connection)))
            _MIGRATION.upgrade()

        with pytest.raises(RuntimeError, match=name):
            await connection.run_sync(apply)
    async with db.async_session_factory() as session:
        assert await session.scalar(text("SELECT required_tools FROM skills WHERE name = :name"), {"name": name}) == (
            required
        )


def test_reissued_update_plan_call_names_the_artifact_editor() -> None:
    error = retired_tool_error("update_plan")
    assert error is not None
    assert error.error_type == "TOOL_RETIRED"
    assert "read_artifact" in str(error) and "update_artifact" in str(error)
