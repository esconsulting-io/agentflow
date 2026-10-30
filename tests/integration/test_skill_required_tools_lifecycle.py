"""PostgreSQL-backed skill ``required_tools`` read/write + convergence tests.

Exercises the real write path added in the skills API:

- ``required_tools`` round-trips through create/read (catalog dict + framework
  ``Skill``) and serializes to ``[]`` when unset.
- ``update_db_skill`` replaces the stored set and bumps ``revision``, and the
  optimistic ``expected_revision`` lock still rejects a stale writer.
- Editing an attached skill's requirements re-converges the holding agent's
  tools (the ``update_skill`` endpoint's critical no-silent-drift behavior):
  re-running the idempotent skill attach assigns a newly-required active tool,
  and a newly-required missing/inactive tool raises loudly, leaving the agent's
  tool assignments untouched.

Runs against a real tenant Postgres (``DATABASE_URL`` + ``TENANT`` required).
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import text

from framework.database.connection import close_database, get_database, set_current_tenant
from framework.models.agent_models import AgentConfig
from framework.services.agent_resource_tool_requirements import attach_agent_resource_with_required_tools
from framework.services.agent_tool_requirements import RequiredToolError
from framework.skills import filter_skills_for_available_tools, get_skill, list_skills
from framework.tools.catalog import SKILL_LOADER_TOOL_NAME

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
        reason="DATABASE_URL or TENANT required",
    ),
]

TENANT = os.getenv("TENANT", "syncly")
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
                    "INSERT INTO tools (id, name, description, source, is_active) "
                    "VALUES (gen_random_uuid(), :name, :description, 'system', true) "
                    "ON CONFLICT (name) DO UPDATE SET is_active = true "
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


async def _agent_tool_names(db, agent_id: str) -> set[str]:
    async with db.async_session_factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT t.name FROM agent_tools at JOIN tools t ON t.id = at.tool_id "
                    "WHERE at.agent_id = :agent_id AND at.is_active = true AND t.is_active = true"
                ),
                {"agent_id": agent_id},
            )
        ).fetchall()
    return {row.name for row in rows}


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


async def _delete_agent(db, agent_id: str) -> None:
    async with db.async_session_factory() as session:
        await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
        await session.commit()


@pytest.mark.asyncio
async def test_required_tools_round_trip_and_empty_default():
    db = await get_database()
    tool_name = f"req-tool-{uuid.uuid4().hex[:16]}"
    tool_id = await _ensure_active_tool(db, tool_name)

    with_req = await _create_custom_skill(db, required_tools=[tool_name])
    without_req = await _create_custom_skill(db, required_tools=None)
    try:
        catalog_row = await db.get_db_skill(id=with_req, include_disabled=True)
        assert catalog_row["required_tools"] == [tool_name]

        skill = await get_skill(db, with_req, include_disabled=True)
        assert skill.required_tools == frozenset({tool_name})

        empty_skill = await get_skill(db, without_req, include_disabled=True)
        assert empty_skill.required_tools == frozenset()

        listed = {s.id: s for s in await list_skills(db=db, include_disabled=True)}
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
        before = await db.get_db_skill(id=skill_id, include_disabled=True)
        assert before["required_tools"] == []
        base_revision = int(before["revision"])

        updated = await db.update_db_skill(skill_id, required_tools=[tool_name])
        assert updated["required_tools"] == [tool_name]
        assert int(updated["revision"]) == base_revision + 1

        # Stale optimistic lock is rejected without mutating the row.
        conflict = await db.update_db_skill(skill_id, required_tools=[], expected_revision=base_revision)
        assert conflict is None
        current = await db.get_db_skill(id=skill_id, include_disabled=True)
        assert current["required_tools"] == [tool_name]
        assert int(current["revision"]) == base_revision + 1
    finally:
        await _delete_skill(db, skill_id)
        await _delete_tool(db, tool_id)


@pytest.mark.asyncio
async def test_requirement_edit_reconverges_attached_agent_and_fails_loud_on_missing_tool():
    db = await get_database()
    # The loader must be active for skill convergence; the required tool is the
    # newly-declared active tool the re-convergence should assign.
    await _ensure_active_tool(db, SKILL_LOADER_TOOL_NAME)
    tool_name = f"req-tool-{uuid.uuid4().hex[:16]}"
    tool_id = await _ensure_active_tool(db, tool_name)

    skill_id = await _create_custom_skill(db, required_tools=None)
    agent_id = f"req-tools-agent-{uuid.uuid4().hex}"
    await db.create_agent(
        AgentConfig(
            id=agent_id,
            name=f"Required Tools Test {uuid.uuid4().hex}",
            description="temporary integration-test agent",
            created_by_user_id=_OWNER,
            is_system_agent=False,
        )
    )
    try:
        # Attach the requirement-free skill: only the loader converges.
        await attach_agent_resource_with_required_tools(db, agent_id, resource_type="skill", resource_id=skill_id)
        names = await _agent_tool_names(db, agent_id)
        assert SKILL_LOADER_TOOL_NAME in names
        assert tool_name not in names

        # Declare a newly-required active tool, then re-converge (what the
        # update_skill endpoint does for every holding agent).
        await db.update_db_skill(skill_id, required_tools=[tool_name])
        await attach_agent_resource_with_required_tools(db, agent_id, resource_type="skill", resource_id=skill_id)
        names = await _agent_tool_names(db, agent_id)
        assert tool_name in names

        # The skill still renders in the agent's available-skills catalog.
        skill = await get_skill(db, skill_id, include_disabled=True)
        assert filter_skills_for_available_tools([skill], frozenset(names)) == [skill]

        # Declaring a missing/inactive tool must fail loud on re-convergence and
        # leave the agent's tool assignments unchanged.
        before_missing = await _agent_tool_names(db, agent_id)
        await db.update_db_skill(skill_id, required_tools=["nonexistent-required-tool"])
        with pytest.raises(
            RequiredToolError, match="Required tools are missing or disabled: nonexistent-required-tool"
        ):
            await attach_agent_resource_with_required_tools(db, agent_id, resource_type="skill", resource_id=skill_id)
        after_missing = await _agent_tool_names(db, agent_id)
        assert after_missing == before_missing
        assert "nonexistent-required-tool" not in after_missing
    finally:
        await _delete_agent(db, agent_id)
        await _delete_skill(db, skill_id)
        await _delete_tool(db, tool_id)
