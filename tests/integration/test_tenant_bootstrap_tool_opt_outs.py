"""Tenant bootstrap converges a tenant-wide tool opt-out that a bundled capability now requires.

Before #1998 an admin could disable any tool tenant-wide, including one a
bundled skill later required (``create_podcast_episode`` under MainAgent's
``podcast-production`` skill on Syncly dev-next). The graph's requirement sync
then failed every deploy's catalog sync for that tenant. Bootstrap re-enables
the opt-out because the capability requires it; targeted writes keep refusing
to compose a selection on a disabled tool.

Real Postgres; skipped without DATABASE_URL. Bootstrap writes the whole tenant
catalog, so it runs in a freshly migrated database the test owns.
"""

from __future__ import annotations

import os

import pytest
import sqlalchemy as sa

from framework.bootstrap.tenant_bootstrap import TenantBootstrapError, bootstrap_tenant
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
                sa.text("SELECT id::text AS id, is_active, extra_metadata FROM tools WHERE name = :name"),
                {"name": TOOL},
            )
        ).one()


async def _set_tenant_opt_out(db, reason: str) -> None:
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                "UPDATE tools SET is_active = false, "
                "extra_metadata = extra_metadata || jsonb_build_object('inactive_reason', CAST(:reason AS text)) "
                "WHERE name = :name"
            ),
            {"name": TOOL, "reason": reason},
        )
        await session.commit()


@pytest.mark.usefixtures("owned_tenant")
async def test_bootstrap_reenables_a_disabled_tool_a_bundled_skill_requires():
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

    await _set_tenant_opt_out(db, "global_disabled")

    # A targeted write still refuses to compose MainAgent on the disabled tool.
    with pytest.raises(RequiredToolError, match=f"Required tools are missing or disabled: {TOOL}$"):
        await sync_agent_tool_requirements(db, agent_ids=[main_agent_id])
    assert (await _tool_row(db)).is_active is False

    result = await bootstrap_tenant(db)

    assert result.errors == []
    row = await _tool_row(db)
    assert row.is_active is True
    assert "inactive_reason" not in row.extra_metadata
    async with db.async_session_factory() as session:
        grant = (
            await session.execute(
                sa.text("SELECT is_active, config FROM agent_tools WHERE agent_id = :agent AND tool_id = :tool"),
                {"agent": main_agent_id, "tool": row.id},
            )
        ).one()
    assert grant.is_active is True
    assert "Skill: podcast-production" in grant.config["_required_by"]


@pytest.mark.usefixtures("owned_tenant")
async def test_bootstrap_does_not_revive_a_deleted_required_tool():
    db = await get_database()
    await bootstrap_tenant(db)
    await _set_tenant_opt_out(db, "deleted")

    with pytest.raises(TenantBootstrapError, match=f"Required tools are missing or disabled: {TOOL}"):
        await bootstrap_tenant(db)
    assert (await _tool_row(db)).is_active is False
