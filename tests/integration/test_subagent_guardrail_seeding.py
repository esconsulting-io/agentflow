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
from framework.guardrails.seeding import seed_default_guardrails_for_agent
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
async def test_create_sub_agent_with_explicit_selection_binds_only_those() -> None:
    set_current_tenant(TENANT)
    try:
        db = await get_database()
        parent_id = await _first_active_parent_agent_id(db)

        # Select a strict subset — only PII. The other built-ins must NOT be bound.
        created = await SubAgentService.create_sub_agent(
            parent_agent_id=parent_id,
            user_id="guardrail-selection-integration-test",
            name=f"Guardrail Subset Test {uuid.uuid4().hex}",
            description="temporary integration-test sub-agent",
            guardrail_ids=[PII_GUARDRAIL_ID],
        )

        # list_active_agent_guardrails is exactly the read _guardrail_ids_for_turn
        # uses to resolve enforcement, so this asserts the runtime input directly.
        bindings = await db.list_active_agent_guardrails(created.id)
        cadence_by_slug = {b["slug"]: b["cadence"] for b in bindings}
        assert cadence_by_slug == {PII_GUARDRAIL_ID: "every_turn"}
        assert ADHERENCE_GUARDRAIL_ID not in cadence_by_slug
        assert ROOST_OPEN_SAFETY_GUARDRAIL_ID not in cadence_by_slug
    finally:
        await close_database()


@pytest.mark.asyncio
async def test_create_sub_agent_with_empty_selection_binds_no_guardrails() -> None:
    set_current_tenant(TENANT)
    try:
        db = await get_database()
        parent_id = await _first_active_parent_agent_id(db)

        created = await SubAgentService.create_sub_agent(
            parent_agent_id=parent_id,
            user_id="guardrail-empty-selection-integration-test",
            name=f"Guardrail Empty Test {uuid.uuid4().hex}",
            description="temporary integration-test sub-agent",
            guardrail_ids=[],
        )

        assert await db.list_active_agent_guardrails(created.id) == []
    finally:
        await close_database()


@pytest.mark.asyncio
async def test_create_time_deselection_survives_bootstrap_reseed() -> None:
    """The exact Bugbot scenario: a create-time opt-out must be durable.

    Create with a strict subset (deselect adherence + roost), then invoke the
    tenant-bootstrap seeding path for that agent — ``seed_default_guardrails_for_agent``
    with no selection, its ``ON CONFLICT DO NOTHING`` reseed. Before the fix that
    reseed backfilled the deselected built-ins as active; the durable inactive
    opt-out rows now block it, so the deselected guardrails stay inactive.
    """
    set_current_tenant(TENANT)
    try:
        db = await get_database()
        parent_id = await _first_active_parent_agent_id(db)

        created = await SubAgentService.create_sub_agent(
            parent_agent_id=parent_id,
            user_id="guardrail-durability-integration-test",
            name=f"Guardrail Durability Test {uuid.uuid4().hex}",
            description="temporary integration-test sub-agent",
            guardrail_ids=[PII_GUARDRAIL_ID],
        )

        # Only PII is active immediately after create.
        active = {b["slug"] for b in await db.list_active_agent_guardrails(created.id)}
        assert active == {PII_GUARDRAIL_ID}

        # Run the bootstrap seeding path (no selection) against this agent, exactly
        # as tenant bootstrap does for every active agent, and commit it.
        async with db.async_session_factory() as session:
            await seed_default_guardrails_for_agent(db, created.id, session=session)
            await session.commit()

        # The deselected built-ins are STILL inactive — bootstrap did not backfill
        # them. This is the durability proof: the create-time opt-out held.
        active_after = {b["slug"] for b in await db.list_active_agent_guardrails(created.id)}
        assert active_after == {PII_GUARDRAIL_ID}
        assert ADHERENCE_GUARDRAIL_ID not in active_after
        assert ROOST_OPEN_SAFETY_GUARDRAIL_ID not in active_after
    finally:
        await close_database()


@pytest.mark.asyncio
async def test_create_time_empty_selection_survives_bootstrap_reseed() -> None:
    """An empty create-time selection opts out of every built-in, durably."""
    set_current_tenant(TENANT)
    try:
        db = await get_database()
        parent_id = await _first_active_parent_agent_id(db)

        created = await SubAgentService.create_sub_agent(
            parent_agent_id=parent_id,
            user_id="guardrail-empty-durability-integration-test",
            name=f"Guardrail Empty Durability Test {uuid.uuid4().hex}",
            description="temporary integration-test sub-agent",
            guardrail_ids=[],
        )
        assert await db.list_active_agent_guardrails(created.id) == []

        async with db.async_session_factory() as session:
            await seed_default_guardrails_for_agent(db, created.id, session=session)
            await session.commit()

        # Still zero active guardrails after the bootstrap reseed.
        assert await db.list_active_agent_guardrails(created.id) == []
    finally:
        await close_database()


@pytest.mark.asyncio
async def test_create_time_deselection_writes_durable_inactive_row() -> None:
    """A deselected built-in gets an is_active=false row (not an absent row).

    The durability mechanism is an explicit inactive junction row, mirroring the
    detach path — so the deselected guardrail is present-but-inactive, which is
    what lets ``ON CONFLICT DO NOTHING`` preserve the opt-out.
    """
    set_current_tenant(TENANT)
    try:
        db = await get_database()
        parent_id = await _first_active_parent_agent_id(db)

        created = await SubAgentService.create_sub_agent(
            parent_agent_id=parent_id,
            user_id="guardrail-optout-row-integration-test",
            name=f"Guardrail Optout Row Test {uuid.uuid4().hex}",
            description="temporary integration-test sub-agent",
            guardrail_ids=[PII_GUARDRAIL_ID],
        )
        adherence_row = await db.get_db_guardrail(slug=ADHERENCE_GUARDRAIL_ID)
        assert adherence_row is not None

        async with db.async_session_factory() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT is_active, assignment_source FROM agent_guardrails "
                        "WHERE agent_id = :aid AND guardrail_id = CAST(:gid AS uuid)"
                    ),
                    {"aid": created.id, "gid": adherence_row["id"]},
                )
            ).first()
        assert row is not None, "deselected guardrail must leave a durable opt-out row, not an absent one"
        assert row.is_active is False
        assert row.assignment_source == "user"
    finally:
        await close_database()


@pytest.mark.asyncio
async def test_create_sub_agent_with_unknown_guardrail_fails_atomically() -> None:
    set_current_tenant(TENANT)
    try:
        db = await get_database()
        parent_id = await _first_active_parent_agent_id(db)
        agent_name = f"Guardrail Unknown Test {uuid.uuid4().hex}"

        with pytest.raises(ValueError, match="not found"):
            await SubAgentService.create_sub_agent(
                parent_agent_id=parent_id,
                user_id="guardrail-unknown-integration-test",
                name=agent_name,
                description="temporary integration-test sub-agent",
                guardrail_ids=["totally_unknown_guardrail"],
            )

        # An invalid selection is rejected before the create transaction opens, so
        # no agent row and no guardrail rows are left behind.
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


@pytest.mark.asyncio
async def test_create_sub_agent_with_catalog_hidden_guardrail_fails_atomically() -> None:
    set_current_tenant(TENANT)
    try:
        db = await get_database()
        parent_id = await _first_active_parent_agent_id(db)
        agent_name = f"Guardrail Hidden Test {uuid.uuid4().hex}"
        roost_row = await db.get_db_guardrail(slug=ROOST_OPEN_SAFETY_GUARDRAIL_ID)
        assert roost_row is not None

        # Hide a built-in from the catalog, then confirm selecting it at create is
        # rejected loudly (mirroring the PUT 409-on-unavailable contract) and the
        # whole create rolls back. Restore availability afterward.
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE guardrails SET available_in_catalog = false WHERE id = CAST(:gid AS uuid)"),
                {"gid": roost_row["id"]},
            )
            await session.commit()
        try:
            with pytest.raises(ValueError, match="unavailable in the catalog"):
                await SubAgentService.create_sub_agent(
                    parent_agent_id=parent_id,
                    user_id="guardrail-hidden-integration-test",
                    name=agent_name,
                    description="temporary integration-test sub-agent",
                    guardrail_ids=[ROOST_OPEN_SAFETY_GUARDRAIL_ID],
                )
        finally:
            async with db.async_session_factory() as session:
                await session.execute(
                    text("UPDATE guardrails SET available_in_catalog = true WHERE id = CAST(:gid AS uuid)"),
                    {"gid": roost_row["id"]},
                )
                await session.commit()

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
