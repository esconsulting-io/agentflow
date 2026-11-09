"""Tenant bootstrap makes available a tool that a bundled capability requires.

A tool can be unavailable in a workspace when a release adds a requirement on it
(``create_podcast_episode`` under MainAgent's ``podcast-production`` skill). The
requirement sync would then fail every deploy's catalog sync for that tenant.
Bootstrap makes the tool available because the capability requires it; targeted
writes keep refusing to compose a selection on an unavailable tool.

Real Postgres; skipped without DATABASE_URL. Bootstrap writes the whole tenant
catalog, so it runs in a freshly migrated database the test owns.
"""

from __future__ import annotations

import os

import pytest
import sqlalchemy as sa

from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.database.connection import get_database
from framework.services.agent_tool_requirements import RequiredToolError, sync_agent_tool_requirements

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

TOOL = "create_podcast_episode"


async def _tool_row(db) -> sa.Row:
    async with db.async_session_factory() as session:
        return (
            await session.execute(
                sa.text("SELECT id::text AS id, available FROM tools WHERE name = :name"),
                {"name": TOOL},
            )
        ).one()


async def _make_unavailable(db) -> None:
    async with db.async_session_factory() as session:
        await session.execute(sa.text("UPDATE tools SET available = false WHERE name = :name"), {"name": TOOL})
        await session.commit()


@pytest.mark.usefixtures("owned_tenant")
async def test_bootstrap_makes_available_an_unavailable_tool_a_bundled_skill_requires():
    db = await get_database()
    await bootstrap_tenant(db)
    async with db.async_session_factory() as session:
        main_agent_id = await session.scalar(sa.text("SELECT id FROM agents WHERE name = 'MainAgent'"))
        assert await session.scalar(
            sa.text(
                "SELECT ags.is_active FROM agent_skills ags JOIN skills s ON s.id = ags.skill_id "
                "WHERE ags.agent_id = :agent AND s.name = 'podcast-production'"
            ),
            {"agent": main_agent_id},
        )

    await _make_unavailable(db)

    # A targeted write still refuses to compose MainAgent on the unavailable tool.
    with pytest.raises(RequiredToolError, match=f"Required tools are missing or unavailable: {TOOL}$"):
        await sync_agent_tool_requirements(db, agent_ids=[main_agent_id])
    assert (await _tool_row(db)).available is False

    result = await bootstrap_tenant(db)

    assert result.errors == []
    row = await _tool_row(db)
    assert row.available is True
    async with db.async_session_factory() as session:
        grant = (
            await session.execute(
                sa.text("SELECT is_active, config FROM agent_tools WHERE agent_id = :agent AND tool_id = :tool"),
                {"agent": main_agent_id, "tool": row.id},
            )
        ).one()
    assert grant.is_active is True
    assert "Skill: podcast-production" in grant.config["_required_by"]
