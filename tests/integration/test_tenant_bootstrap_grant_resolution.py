"""Bootstrap must refuse a slug-id system agent with an actionable error and stop there.

``agents.id`` is varchar and bootstrap's system-agent upsert keys on name, so
a stray slug-id row that claims a system agent's name (toolkit import, fixture
leftovers) is adopted as that agent. Before the grant lookup validated its
rows, that surfaced as ``asyncpg.InvalidTextRepresentationError: invalid input
syntax for type uuid`` from deep inside the seeding INSERT — bricking the
whole tenant bootstrap without naming the row to fix.

Real Postgres; skipped without DATABASE_URL. The impostor is planted in a
freshly migrated tenant database the test owns: bootstrap prunes orphaned
system agents, so running it against a shared tenant would delete that
tenant's real MainAgent row.
"""

from __future__ import annotations

import os

import pytest
import sqlalchemy as sa

from framework.bootstrap.tenant_bootstrap import TenantBootstrapError, bootstrap_tenant
from framework.database.connection import get_database

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

IMPOSTOR_ID = "itk-fixture-main-agent"


@pytest.fixture
async def impostor_tenant(owned_tenant):
    """A freshly migrated tenant whose only MainAgent row carries a slug id."""
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                "INSERT INTO agents (id, name, is_system_agent, is_active) VALUES (:impostor, 'MainAgent', true, true)"
            ),
            {"impostor": IMPOSTOR_ID},
        )
        await session.commit()
    return owned_tenant


@pytest.mark.usefixtures("impostor_tenant")
async def test_bootstrap_names_the_slug_id_row_instead_of_crashing_on_a_cast():
    db = await get_database()

    with pytest.raises(TenantBootstrapError) as excinfo:
        await bootstrap_tenant(db)

    message = str(excinfo.value)
    # The failure must be the diagnosable refusal, carrying the row to fix —
    # not the untraceable uuid-cast crash it used to be.
    assert excinfo.value.step == "resource catalog"
    assert IMPOSTOR_ID in message
    assert "non-UUID" in message
    assert "invalid input syntax" not in message
    # Bootstrap stops at the failing step: no later step writes the tenant.
    async with db.async_session_factory() as session:
        assert await session.scalar(sa.text("SELECT count(*) FROM scheduled_jobs")) == 0
