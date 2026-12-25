"""Migration 0378 keeps canvases for agents that reached them only through a retired canvas tool."""

from __future__ import annotations

import importlib
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import func, text

from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import Agent, ArtifactModel, SkillFile, SkillModel
from agentflow_core.runtime_resources.artifacts import list_runtime_artifacts
from agentflow_core.runtime_resources.skills import list_runtime_skills
from agentflow_core.tools.assignment import SYSTEM_DEFAULT_ASSIGNMENT_SOURCE, USER_ASSIGNMENT_SOURCE

pytestmark = [pytest.mark.integration, pytest.mark.database]

_MIGRATION = importlib.import_module(
    "agentflow_core.migrations.versions.0378_grant_canvas_artifacts_from_retired_tools"
)
_SKILL_MIGRATION = importlib.import_module(
    "agentflow_core.migrations.versions.0382_migrate_retired_canvas_skill_requirements"
)


async def _tool_id(session, name: str) -> str:
    await session.execute(
        text(
            "INSERT INTO tools (id, name, source) VALUES (gen_random_uuid(), :name, 'system') "
            "ON CONFLICT (name) DO NOTHING"
        ),
        {"name": name},
    )
    return (await session.execute(text("SELECT id::text FROM tools WHERE name = :name"), {"name": name})).scalar_one()


async def _grants(session, agent_id: str) -> dict[str, tuple[bool, str]]:
    rows = await session.execute(
        text(
            "SELECT artifact.name, grant_row.is_active, grant_row.assignment_source FROM agent_artifacts AS grant_row "
            "JOIN artifacts AS artifact ON artifact.id = grant_row.artifact_id WHERE grant_row.agent_id = :agent_id"
        ),
        {"agent_id": agent_id},
    )
    return {row.name: (row.is_active, row.assignment_source) for row in rows}


async def test_saved_skill_canvas_requirements_migrate_without_losing_content_or_bootstrap(
    _legacy_lifecycle_database, processing_tenant: str, processing_tool_catalog: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saved canvas skills must bootstrap and compose both artifact playbooks after retirement, preserving
    authored data, unrelated dependencies, inactive state and optimistic revisions across repeat upgrades."""
    db = await get_database()
    await bootstrap_tenant(db)
    suffix = uuid4().hex[:12]
    agent_id = f"canvas-skill-{suffix}"
    ids = {name: uuid4() for name in ("active", "inactive", "unaffected")}
    # This was the valid pre-retirement maximum; migration must not make the saved skill unreadable.
    full_artifacts = [f"retained_{suffix}_{index}" for index in range(20)]
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=agent_id, is_system_agent=False))
        session.add_all(
            ArtifactModel(id=uuid4(), name=name, label=name, description="Existing artifact type")
            for name in full_artifacts
        )
        for name, tools, artifacts, active in (
            ("active", ["create_html_canvas", "search_web", "create_motion_html_canvas"], ["html_canvas"], True),
            ("inactive", ["create_motion_html_canvas", "create_html_canvas"], full_artifacts, False),
            ("unaffected", ["search_web"], [], True),
        ):
            session.add(
                SkillModel(
                    id=ids[name],
                    name=f"canvas-{name}-{suffix}",
                    description="Saved tenant workflow",
                    body="Preserve this authored text mentioning create_html_canvas.",
                    tags=["canvas"],
                    frontmatter={"audience": "tenant authored", "requires_any_tools": ["historical text"]},
                    required_tools=tools,
                    required_artifacts=artifacts,
                    archived_at=None if active else func.now(),
                    available=active,
                    created_by_user_id=str(uuid4()) if name == "inactive" else None,
                    revision=7,
                )
            )
        await session.flush()
        session.add(SkillFile(skill_id=ids["active"], path="template.md", content="Saved template"))
        await session.execute(
            text("INSERT INTO agent_skills (agent_id, skill_id, is_active) VALUES (:agent, :skill, true)"),
            {"agent": agent_id, "skill": ids["active"]},
        )
        await session.commit()

    async def snapshots():
        async with db.async_session_factory() as session:
            rows = await session.execute(
                text("SELECT * FROM skills WHERE id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": list(ids.values())},
            )
            return {row["id"]: dict(row) for row in rows.mappings()}

    before = await snapshots()

    async def upgrade():
        async with db.async_session_factory() as session:
            connection = await session.connection()

            def apply(sync_connection):
                monkeypatch.setattr(_SKILL_MIGRATION, "op", Operations(MigrationContext.configure(sync_connection)))
                _SKILL_MIGRATION.upgrade()

            await connection.run_sync(apply)
            await session.commit()

    await upgrade()
    after = await snapshots()
    expected = {
        "active": (["search_web"], ["html_canvas", "motion_html_canvas"]),
        "inactive": ([], [*full_artifacts, "html_canvas", "motion_html_canvas"]),
    }
    for name, (tools, artifacts) in expected.items():
        skill_id = ids[name]
        changed = {"required_tools", "required_artifacts", "revision", "updated_at"}
        assert {k: v for k, v in after[skill_id].items() if k not in changed} == {
            k: v for k, v in before[skill_id].items() if k not in changed
        }
        assert after[skill_id]["required_tools"] == tools
        assert after[skill_id]["required_artifacts"] == artifacts
        assert after[skill_id]["revision"] == 8
    assert after[ids["unaffected"]] == before[ids["unaffected"]]
    assert (
        await ContentCatalogStore(db).update_db_skill(
            str(ids["active"]), body="Stale editor content", expected_revision=7
        )
        is None
    )
    assert await snapshots() == after
    await upgrade()
    assert await snapshots() == after
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(
                text("SELECT content FROM skill_files WHERE skill_id = :id AND path = 'template.md'"),
                {"id": ids["active"]},
            )
            == "Saved template"
        )
    await bootstrap_tenant(db)
    artifacts = {artifact.name for artifact in await list_runtime_artifacts(db=db, agent_id=agent_id)}
    skills = {skill.name for skill in await list_runtime_skills(db=db, agent_id=agent_id)}
    assert {"html_canvas", "motion_html_canvas"} <= artifacts
    assert {f"canvas-active-{suffix}", "html-canvas", "motion-html-canvas"} <= skills


async def test_retired_canvas_tool_assignments_become_artifact_grants_with_their_source(
    _legacy_lifecycle_database, processing_tenant: str, processing_tool_catalog: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an agent with an active retired canvas tool loses the canvas type and its playbook, when the grant
    does not keep the assignment's source, when an inactive assignment grants anything, or when an existing grant
    (including an explicit removal) is overwritten."""
    db = await get_database()
    await bootstrap_tenant(db)
    suffix = uuid4().hex[:12]
    agents = {role: f"canvas-grant-{role}-{suffix}" for role in ("user", "seeded", "inactive", "removed")}
    async with db.async_session_factory() as session:
        session.add_all(
            Agent(id=agent_id, name=f"CanvasGrant{role}{suffix}", is_system_agent=False)
            for role, agent_id in agents.items()
        )
        await session.flush()
        canvas_tool = await _tool_id(session, "create_html_canvas")
        motion_tool = await _tool_id(session, "create_motion_html_canvas")
        for role, tool_id, active, source in (
            ("user", canvas_tool, True, USER_ASSIGNMENT_SOURCE),
            ("seeded", motion_tool, True, SYSTEM_DEFAULT_ASSIGNMENT_SOURCE),
            ("inactive", canvas_tool, False, USER_ASSIGNMENT_SOURCE),
            ("removed", canvas_tool, True, USER_ASSIGNMENT_SOURCE),
        ):
            await session.execute(
                text(
                    "INSERT INTO agent_tools (agent_id, tool_id, config, is_active, assignment_source) "
                    "VALUES (:agent_id, CAST(:tool_id AS uuid), '{}'::jsonb, :active, :source)"
                ),
                {"agent_id": agents[role], "tool_id": tool_id, "active": active, "source": source},
            )
        await session.execute(
            text(
                "INSERT INTO agent_artifacts (agent_id, artifact_id, is_active, assignment_source) "
                "SELECT :agent_id, id, false, 'user' FROM artifacts "
                "WHERE name = 'html_canvas' AND created_by_user_id IS NULL"
            ),
            {"agent_id": agents["removed"]},
        )
        await session.commit()

    try:
        async with db.async_session_factory() as session:
            connection = await session.connection()

            def upgrade(sync_connection) -> None:
                monkeypatch.setattr(_MIGRATION, "op", Operations(MigrationContext.configure(sync_connection)))
                _MIGRATION.upgrade()

            await connection.run_sync(upgrade)
            await session.commit()

        async with db.async_session_factory() as session:
            grants = {role: await _grants(session, agent_id) for role, agent_id in agents.items()}
        assert grants == {
            "user": {"html_canvas": (True, USER_ASSIGNMENT_SOURCE)},
            "seeded": {"motion_html_canvas": (True, SYSTEM_DEFAULT_ASSIGNMENT_SOURCE)},
            "inactive": {},
            "removed": {"html_canvas": (False, USER_ASSIGNMENT_SOURCE)},
        }

        user_artifacts = {artifact.name for artifact in await list_runtime_artifacts(db=db, agent_id=agents["user"])}
        user_skills = {skill.name for skill in await list_runtime_skills(db=db, agent_id=agents["user"])}
        assert "html_canvas" in user_artifacts and "html-canvas" in user_skills
        motion_artifacts = {
            artifact.name for artifact in await list_runtime_artifacts(db=db, agent_id=agents["seeded"])
        }
        motion_skills = {skill.name for skill in await list_runtime_skills(db=db, agent_id=agents["seeded"])}
        assert {"html_canvas", "motion_html_canvas"} <= motion_artifacts
        assert "motion-html-canvas" in motion_skills
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": list(agents.values())})
            await session.commit()
