"""PostgreSQL-backed skill ``required_tools`` read/write + convergence tests.

Exercises the real write path added in the skills API:

- ``required_tools`` round-trips through create/read (catalog dict + framework
  ``Skill``) and serializes to ``[]`` when unset.
- ``update_db_skill`` replaces the stored set and bumps ``revision``, and the
  optimistic ``expected_revision`` lock still rejects a stale writer.
Atomic consumer convergence and rollback are exercised by the shared
requirement lifecycle suite and the real skill-update API flow.

Runs against a real tenant Postgres (``DATABASE_URL`` + ``TENANT`` required).
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import text

from framework.database.connection import close_database, get_database, set_current_tenant
from framework.skills import get_skill_by_id, list_skills

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
        reason="DATABASE_URL or TENANT required",
    ),
]

TENANT = os.getenv("TENANT", "contoso")
_OWNER = "skill-required-tools-integration-test"


@pytest.fixture(autouse=True)
def _tenant_context():
    set_current_tenant(TENANT)
    try:
        yield
    finally:
        set_current_tenant(None)


@pytest.fixture(autouse=True)
async def _fresh_db_instance():
    await close_database()
    yield
    await close_database()


async def _ensure_active_tool(db, name: str) -> str:
    """Upsert ``name`` as an active system tool for the tenant and return its id.

    A migrated-but-unseeded CI database (``alembic upgrade head`` only) has an
    empty ``tools`` table, so the required tool (and, for convergence, the
    ``load_skill`` loader) must be seeded active before exercising the attach.
    """
    async with db.async_session_factory() as session:
        row = (
            await session.execute(
                text(
                    "INSERT INTO tools (id, name, description, source, available) "
                    "VALUES (gen_random_uuid(), :name, :description, 'system', true) "
                    "ON CONFLICT (name) DO UPDATE SET available = true, archived_at = NULL "
                    "RETURNING id::text AS id"
                ),
                {"name": name, "description": "temporary integration-test tool"},
            )
        ).one()
        await session.commit()
    return str(row.id)


async def _delete_tool(db, tool_id: str) -> None:
    async with db.async_session_factory() as session:
        await session.execute(text("DELETE FROM tools WHERE id = CAST(:id AS uuid)"), {"id": tool_id})
        await session.commit()


async def _create_custom_skill(db, *, required_tools: list[str] | None) -> str:
    row = await db.create_db_skill(
        name=f"req-tools-{uuid.uuid4().hex[:16]}",
        description="temporary integration-test skill",
        body="# Instructions",
        required_tools=required_tools,
        created_by_user_id=_OWNER,
    )
    return row["id"]


async def _delete_skill(db, skill_id: str) -> None:
    async with db.async_session_factory() as session:
        await session.execute(text("DELETE FROM skills WHERE id = CAST(:id AS uuid)"), {"id": skill_id})
        await session.commit()


@pytest.mark.asyncio
async def test_required_tools_round_trip_and_empty_default():
    db = await get_database()
    tool_name = f"req-tool-{uuid.uuid4().hex[:16]}"
    tool_id = await _ensure_active_tool(db, tool_name)

    with_req = await _create_custom_skill(db, required_tools=[tool_name])
    without_req = await _create_custom_skill(db, required_tools=None)
    try:
        catalog_row = await db.get_db_skill(id=with_req, include_unavailable=True)
        assert catalog_row["required_tools"] == [tool_name]

        skill = await get_skill_by_id(db, uuid.UUID(with_req), include_unavailable=True)
        assert skill.required_tools == frozenset({tool_name})

        empty_skill = await get_skill_by_id(db, uuid.UUID(without_req), include_unavailable=True)
        assert empty_skill.required_tools == frozenset()

        listed = {s.id: s for s in await list_skills(db=db, include_unavailable=True)}
        assert listed[with_req].required_tools == frozenset({tool_name})
        assert listed[without_req].required_tools == frozenset()
    finally:
        await _delete_skill(db, with_req)
        await _delete_skill(db, without_req)
        await _delete_tool(db, tool_id)


@pytest.mark.asyncio
async def test_update_required_tools_changes_set_and_bumps_revision():
    db = await get_database()
    tool_name = f"req-tool-{uuid.uuid4().hex[:16]}"
    tool_id = await _ensure_active_tool(db, tool_name)

    skill_id = await _create_custom_skill(db, required_tools=None)
    try:
        before = await db.get_db_skill(id=skill_id, include_unavailable=True)
        assert before["required_tools"] == []
        base_revision = int(before["revision"])

        updated = await db.update_db_skill(skill_id, required_tools=[tool_name])
        assert updated["required_tools"] == [tool_name]
        assert int(updated["revision"]) == base_revision + 1

        # Stale optimistic lock is rejected without mutating the row.
        conflict = await db.update_db_skill(skill_id, required_tools=[], expected_revision=base_revision)
        assert conflict is None
        current = await db.get_db_skill(id=skill_id, include_unavailable=True)
        assert current["required_tools"] == [tool_name]
        assert int(current["revision"]) == base_revision + 1
    finally:
        await _delete_skill(db, skill_id)
        await _delete_tool(db, tool_id)
