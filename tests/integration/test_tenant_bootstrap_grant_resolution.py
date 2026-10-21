"""Bootstrap must refuse a slug-id system agent with an actionable error.

``agents.id`` is varchar and bootstrap's system-agent upsert keys on name, so
a stray slug-id row that claims a system agent's name (toolkit import, fixture
leftovers) is adopted as that agent. Before the grant lookup validated its
rows, that surfaced as ``asyncpg.InvalidTextRepresentationError: invalid input
syntax for type uuid`` from deep inside the seeding INSERT — bricking the
whole tenant bootstrap without naming the row to fix.

Real tenant Postgres; skipped without DATABASE_URL. The real MainAgent row's
name is quarantined for the duration (names carry no FK edges; ids do) and
restored afterwards, so the impostor is adopted exactly the way production
would adopt it.
"""

from __future__ import annotations

import os

import pytest
import sqlalchemy as sa

from framework.bootstrap.tenant_bootstrap import TenantBootstrapError, bootstrap_tenant
from framework.database.connection import get_database, set_current_tenant

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

TEST_TENANT = os.getenv("TENANT", "syncly")
IMPOSTOR_ID = "itk-fixture-main-agent"
QUARANTINE_NAME = "MainAgent__grant_resolution_quarantine"


@pytest.fixture(autouse=True)
def _tenant_context():
    set_current_tenant(TEST_TENANT)
    try:
        yield
    finally:
        set_current_tenant(None)


@pytest.fixture(autouse=True)
async def _impostor_main_agent():
    """Swap the canonical MainAgent name onto a slug-id row, restore after."""
    db = await get_database()

    async def _cleanup() -> None:
        async with db.async_session_factory() as session:
            for statement in (
                "DELETE FROM agent_skills WHERE agent_id = :impostor",
                "DELETE FROM agent_artifacts WHERE agent_id = :impostor",
                "DELETE FROM agents WHERE id = :impostor",
            ):
                await session.execute(sa.text(statement), {"impostor": IMPOSTOR_ID})
            await session.execute(
                sa.text("UPDATE agents SET name = 'MainAgent' WHERE name = :quarantine"),
                {"quarantine": QUARANTINE_NAME},
            )
            await session.commit()

    await _cleanup()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE agents SET name = :quarantine WHERE name = 'MainAgent'"),
            {"quarantine": QUARANTINE_NAME},
        )
        await session.execute(
            sa.text(
                "INSERT INTO agents (id, name, is_system_agent, is_active) VALUES (:impostor, 'MainAgent', true, true)"
            ),
            {"impostor": IMPOSTOR_ID},
        )
        await session.commit()
    try:
        yield
    finally:
        await _cleanup()


async def test_bootstrap_names_the_slug_id_row_instead_of_crashing_on_a_cast():
    db = await get_database()

    with pytest.raises(TenantBootstrapError) as excinfo:
        await bootstrap_tenant(db, select_revision=True)

    message = str(excinfo.value)
    # The failure must be the diagnosable refusal, carrying the row to fix —
    # not the untraceable uuid-cast crash it used to be.
    assert IMPOSTOR_ID in message
    assert "non-UUID" in message
    assert "invalid input syntax" not in message
