"""Tool retirement migrations let tenants whose saved skills require retired tools bootstrap again."""

from __future__ import annotations

import importlib
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import func, text

from agentflow_core._migration_imports import migration_imports
from agentflow_core.bootstrap.tenant_bootstrap import TenantBootstrapError, bootstrap_tenant
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import Agent, SkillModel
from agentflow_core.runtime_resources.skills import list_runtime_skills

pytestmark = [pytest.mark.integration, pytest.mark.database]

_MIGRATION = importlib.import_module("agentflow_core.migrations.versions.0384_drop_retired_tool_skill_requirements")


async def test_saved_skill_retired_tool_requirements_rewrite_and_bootstrap_converges(
    _legacy_lifecycle_database, processing_tenant: str, processing_tool_catalog: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A selected skill naming a retired tool fails tenant bootstrap; after the upgrade every retired name is
    replaced by its successor or removed, authored data and unrelated rows are untouched, a repeat upgrade
    changes nothing, and bootstrap grants the successors to the agent selecting the skill."""
    db = await get_database()
    await bootstrap_tenant(db)
    suffix = uuid4().hex[:12]
    agent_id = f"retired-tool-skill-{suffix}"
    saved = {
        "successors": (["model_election", "search_web", "read_file", "create_artifact_for_review"], True),
        "existing-successor": (["model_council", "model_election"], True),
        "removed": (
            ["get_user_location", "get_current_weather", "search_web", "get_weather_forecast", "validate_artifact"],
            True,
        ),
        "inactive": (["read_file", "validate_artifact"], False),
        "clock": (["get_current_time", "search_web"], True),
        "unaffected": (["search_web"], True),
    }
    ids = {key: uuid4() for key in saved}
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=agent_id, is_system_agent=False))
        session.add_all(
            SkillModel(
                id=ids[key],
                name=f"retired-{key}-{suffix}",
                description="Saved tenant workflow",
                body="Preserve this authored text mentioning read_file.",
                frontmatter={"audience": "tenant authored"},
                required_tools=tools,
                archived_at=None if active else func.now(),
                available=active,
                revision=4,
            )
            for key, (tools, active) in saved.items()
        )
        await session.flush()
        for key, (_, active) in saved.items():
            if active:
                await session.execute(
                    text("INSERT INTO agent_skills (agent_id, skill_id, is_active) VALUES (:agent, :skill, true)"),
                    {"agent": agent_id, "skill": ids[key]},
                )
        await session.commit()

    with pytest.raises(TenantBootstrapError):
        await bootstrap_tenant(db)

    async def snapshots():
        async with db.async_session_factory() as session:
            rows = await session.execute(
                text("SELECT * FROM skills WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": list(ids.values())}
            )
            return {row["id"]: dict(row) for row in rows.mappings()}

    async def upgrade():
        async with db.async_session_factory() as session:
            connection = await session.connection()

            @migration_imports()
            def apply(sync_connection):
                monkeypatch.setattr(_MIGRATION, "op", Operations(MigrationContext.configure(sync_connection)))
                _MIGRATION.upgrade()
                for revision in ("0512_retire_create_artifact", "0514_retire_current_time"):
                    retire = importlib.import_module(f"agentflow_core.migrations.versions.{revision}")
                    monkeypatch.setattr(retire, "op", Operations(MigrationContext.configure(sync_connection)))
                    retire.upgrade()

            await connection.run_sync(apply)
            await session.commit()

    before = await snapshots()
    await upgrade()
    after = await snapshots()
    expected = {
        "successors": ["search_web", "model_council", "read_attachment"],
        "existing-successor": ["model_council"],
        "removed": ["search_web"],
        "clock": ["search_web"],
        "inactive": ["read_attachment"],
    }
    changed = {"required_tools", "revision", "updated_at"}
    for key, tools in expected.items():
        skill_id = ids[key]
        assert {k: v for k, v in after[skill_id].items() if k not in changed} == {
            k: v for k, v in before[skill_id].items() if k not in changed
        }
        assert after[skill_id]["required_tools"] == tools
        assert after[skill_id]["revision"] > 4
    assert after[ids["unaffected"]] == before[ids["unaffected"]]
    await upgrade()
    assert await snapshots() == after

    await bootstrap_tenant(db)
    async with db.async_session_factory() as session:
        granted = set(
            (
                await session.execute(
                    text(
                        "SELECT tool.name FROM agent_tools AS grant_row "
                        "JOIN tools AS tool ON tool.id = grant_row.tool_id "
                        "WHERE grant_row.agent_id = :agent_id AND grant_row.is_active"
                    ),
                    {"agent_id": agent_id},
                )
            ).scalars()
        )
    assert {"model_council", "read_attachment", "search_web"} <= granted
    assert granted.isdisjoint({"create_artifact", "get_current_time"})
    skills = {skill.name for skill in await list_runtime_skills(db=db, agent_id=agent_id)}
    assert {f"retired-{key}-{suffix}" for key, (_, active) in saved.items() if active} <= skills
