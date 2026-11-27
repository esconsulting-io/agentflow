"""Migration 0378 keeps canvases for agents that reached them only through a retired canvas tool."""

from __future__ import annotations

import importlib
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import text

from framework.artifacts.runtime import list_runtime_artifacts
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.database.connection import get_database
from framework.database.migration_models import Agent
from framework.skills.runtime import list_runtime_skills
from framework.tools.assignment import SYSTEM_DEFAULT_ASSIGNMENT_SOURCE, USER_ASSIGNMENT_SOURCE

pytestmark = [pytest.mark.integration, pytest.mark.database]

_MIGRATION = importlib.import_module("migrations.versions.0378_grant_canvas_artifacts_from_retired_tools")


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


async def test_retired_canvas_tool_assignments_become_artifact_grants_with_their_source(
    processing_tenant: str, processing_tool_catalog: None, monkeypatch: pytest.MonkeyPatch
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
