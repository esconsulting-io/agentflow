"""Real-DB check: creating a sub-agent seeds the tenant's default guardrails.

Enforcement resolves each turn's guardrails from the agent's active
``agent_guardrails`` junction rows. A freshly created agent must therefore carry
the built-in bindings at their shipped cadences, exactly like a
bootstrap-seeded agent — otherwise it would chat with zero guardrails until the
next tenant bootstrap.
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import text

from framework.database.connection import close_database, get_database, set_current_tenant
from framework.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    PII_GUARDRAIL_ID,
    ROOST_OPEN_SAFETY_GUARDRAIL_ID,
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

# Shipped cadences for the built-in guardrails (parity with bootstrap seeding).
_EXPECTED_CADENCES = {
    PII_GUARDRAIL_ID: "every_turn",
    ADHERENCE_GUARDRAIL_ID: "first_message",
    ROOST_OPEN_SAFETY_GUARDRAIL_ID: "first_message",
}


async def _first_active_parent_agent_id(db) -> str:
    async with db.async_session_factory() as session:
        row = (
            await session.execute(text("SELECT id FROM agents WHERE is_active = true ORDER BY created_at LIMIT 1"))
        ).first()
    if row is None:
        pytest.skip("tenant has no active agent to use as sub-agent parent")
    return row.id


@pytest.mark.asyncio
async def test_create_sub_agent_seeds_default_guardrails() -> None:
    set_current_tenant(TENANT)
    try:
        db = await get_database()
        parent_id = await _first_active_parent_agent_id(db)

        created = await SubAgentService.create_sub_agent(
            parent_agent_id=parent_id,
            user_id="guardrail-seeding-integration-test",
            name=f"Guardrail Seed Test {uuid.uuid4().hex}",
            description="temporary integration-test sub-agent",
        )

        bindings = await db.list_active_agent_guardrails(created.id)
        cadence_by_slug = {b["slug"]: b["cadence"] for b in bindings}

        # A new agent carries every built-in at its shipped cadence — the exact
        # enforcement input a bootstrap-seeded agent has (pii every turn;
        # roost + adherence first message).
        assert cadence_by_slug == _EXPECTED_CADENCES
    finally:
        await close_database()


@pytest.mark.asyncio
async def test_unassign_guardrail_requires_active_binding() -> None:
    set_current_tenant(TENANT)
    try:
        db = await get_database()
        parent_id = await _first_active_parent_agent_id(db)
        created = await SubAgentService.create_sub_agent(
            parent_agent_id=parent_id,
            user_id="guardrail-detach-integration-test",
            name=f"Guardrail Detach Test {uuid.uuid4().hex}",
            description="temporary integration-test sub-agent",
        )
        pii_row = await db.get_db_guardrail(slug=PII_GUARDRAIL_ID)
        assert pii_row is not None
        pii_uuid = pii_row["id"]

        # Detaching an active binding deactivates it and reports success.
        assert await db.unassign_guardrail(created.id, pii_uuid) is True
        remaining = {b["slug"] for b in await db.list_active_agent_guardrails(created.id)}
        assert PII_GUARDRAIL_ID not in remaining

        # Detaching the now-inactive binding must report False (endpoint -> 404),
        # not silently succeed by matching the inactive row.
        assert await db.unassign_guardrail(created.id, pii_uuid) is False

        # Detaching a guardrail that was never assigned must also report False.
        never_assigned = await SubAgentService.create_sub_agent(
            parent_agent_id=parent_id,
            user_id="guardrail-detach-integration-test",
            name=f"Guardrail Detach None {uuid.uuid4().hex}",
            description="temporary integration-test sub-agent",
        )
        adherence_row = await db.get_db_guardrail(slug=ADHERENCE_GUARDRAIL_ID)
        assert adherence_row is not None
        # Manually clear the seeded adherence binding row entirely to model a
        # never-assigned resource, then confirm detach reports False.
        async with db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM agent_guardrails WHERE agent_id = :aid AND guardrail_id = CAST(:gid AS uuid)"),
                {"aid": never_assigned.id, "gid": adherence_row["id"]},
            )
            await session.commit()
        assert await db.unassign_guardrail(never_assigned.id, adherence_row["id"]) is False
    finally:
        await close_database()


@pytest.mark.asyncio
async def test_create_sub_agent_rolls_back_when_guardrail_seeding_fails(monkeypatch) -> None:
    set_current_tenant(TENANT)
    try:
        db = await get_database()
        parent_id = await _first_active_parent_agent_id(db)
        agent_name = f"Guardrail Rollback Test {uuid.uuid4().hex}"

        # Force the in-transaction seeding to fail after the agent row is inserted
        # and flushed; the whole transaction must roll back.
        async def _boom(*_args, **_kwargs):
            raise RuntimeError("simulated guardrail seeding failure")

        monkeypatch.setattr(db, "assign_guardrail_if_absent_in_session", _boom)

        with pytest.raises(RuntimeError, match="simulated guardrail seeding failure"):
            await SubAgentService.create_sub_agent(
                parent_agent_id=parent_id,
                user_id="guardrail-rollback-integration-test",
                name=agent_name,
                description="temporary integration-test sub-agent",
            )

        # No agent row persisted → no unguarded agent left behind.
        async with db.async_session_factory() as session:
            count = (
                await session.execute(
                    text("SELECT count(*) FROM agents WHERE name = :name"),
                    {"name": agent_name},
                )
            ).scalar()
        assert count == 0
    finally:
        await close_database()
