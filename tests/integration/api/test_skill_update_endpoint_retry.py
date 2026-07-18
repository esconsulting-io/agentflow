"""Endpoint-level regression test for the skill ``required_tools`` retry flow.

Reproduces the documented "activate the missing tool, then re-PUT and retry"
recovery through the real ``PUT /api/v1/skills/{id}`` endpoint (not the DB helper
directly), because the bug lived in the endpoint: convergence used to be gated on
the request *changing* the stored ``required_tools``. Since the row is written
before convergence runs, the first PUT persists the new set, so a same-value
retry saw "no change" and silently skipped re-convergence — leaving the holding
agent without the required tool and the skill hidden from ``<available_skills>``
forever.

The retry must converge on actual agent state, not the request delta:

1. Attach a no-requirement custom skill to a real agent.
2. PUT the skill adding ``required_tools=[<tool inactive for the tenant>]`` →
   409, agent unchanged, but the row now stores the new set.
3. Activate that tool for the tenant.
4. Re-PUT the SAME ``required_tools`` → 200, the agent now holds the tool, and
   the skill renders in ``filter_skills_for_available_tools``.

Runs against a real tenant Postgres (``DATABASE_URL`` required).
"""

from __future__ import annotations

import os
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text

from app.asgi import app
from app.middleware.auth0_middleware import get_current_user
from framework.database.connection import close_database, get_database, set_current_tenant
from framework.models.agent_models import AgentConfig
from framework.services.agent_resource_tool_requirements import attach_agent_resource_with_required_tools
from framework.skills import filter_skills_for_available_tools, get_skill
from framework.tools.catalog import SKILL_LOADER_TOOL_NAME
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

TENANT = os.getenv("TENANT", "syncly")
_OWNER = "skill-retry-endpoint-test"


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


@pytest.fixture
def admin_client():
    # ``dev|local-dev-user`` short-circuits ``require_tenant_admin_principal`` to
    # admin without hitting the Syncly Core API (CI doesn't run Core).
    app.dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("dev|local-dev-user"),
        email="admin@example.com",
        tenant_name=TENANT,
        principal_type="user",
        token_scopes=[],
        raw_token=None,
    )
    try:
        yield AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    finally:
        app.dependency_overrides.pop(get_current_user, None)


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


async def _ensure_active_tool(db, name: str) -> None:
    """Upsert ``name`` as an active system tool for the tenant.

    Skill convergence requires the ``load_skill`` loader to be an active tool for
    the tenant. A migrated-but-unseeded CI database (``alembic upgrade head`` only)
    has an empty ``tools`` table, so seed the loader before attaching any skill.
    """
    async with db.async_session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO tools (id, name, description, source, is_active) "
                "VALUES (gen_random_uuid(), :name, :description, 'system', true) "
                "ON CONFLICT (name) DO UPDATE SET is_active = true"
            ),
            {"name": name, "description": "skill loader (integration-test seed)"},
        )
        await session.commit()


async def _create_inactive_tool(db, name: str) -> str:
    async with db.async_session_factory() as session:
        row = (
            await session.execute(
                text(
                    "INSERT INTO tools (id, name, description, source, is_active) "
                    "VALUES (gen_random_uuid(), :name, :description, 'custom', false) "
                    "RETURNING id::text AS id"
                ),
                {"name": name, "description": "temporary retry-test tool"},
            )
        ).one()
        await session.commit()
    return str(row.id)


async def _set_tool_active(db, tool_id: str, active: bool) -> None:
    async with db.async_session_factory() as session:
        await session.execute(
            text("UPDATE tools SET is_active = :active WHERE id = CAST(:id AS uuid)"),
            {"active": active, "id": tool_id},
        )
        await session.commit()


async def _delete_tool(db, tool_id: str) -> None:
    async with db.async_session_factory() as session:
        await session.execute(text("DELETE FROM tools WHERE id = CAST(:id AS uuid)"), {"id": tool_id})
        await session.commit()


async def _delete_skill(db, skill_id: str) -> None:
    async with db.async_session_factory() as session:
        await session.execute(text("DELETE FROM skills WHERE id = CAST(:id AS uuid)"), {"id": skill_id})
        await session.commit()


async def _delete_agent(db, agent_id: str) -> None:
    async with db.async_session_factory() as session:
        await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
        await session.commit()


@pytest.mark.asyncio
async def test_same_value_retry_after_activation_converges_agent(admin_client):
    db = await get_database()

    tool_name = f"retry-tool-{uuid.uuid4().hex[:16]}"
    tool_id = await _create_inactive_tool(db, tool_name)

    skill_row = await db.create_db_skill(
        name=f"retry-skill-{uuid.uuid4().hex[:16]}",
        description="temporary retry-test skill",
        body="# Instructions",
        required_tools=None,
        created_by_user_id=_OWNER,
    )
    skill_id = skill_row["id"]

    agent_id = f"retry-agent-{uuid.uuid4().hex}"
    await db.create_agent(
        AgentConfig(
            id=agent_id,
            name=f"Retry Test {uuid.uuid4().hex}",
            description="temporary retry-test agent",
            created_by_user_id=_OWNER,
            is_system_agent=False,
        )
    )

    # The loader must be an active tenant tool before any skill attach converges.
    await _ensure_active_tool(db, SKILL_LOADER_TOOL_NAME)

    try:
        # Attach the requirement-free skill: only the loader converges.
        await attach_agent_resource_with_required_tools(db, agent_id, resource_type="skill", resource_id=skill_id)
        names = await _agent_tool_names(db, agent_id)
        assert SKILL_LOADER_TOOL_NAME in names
        assert tool_name not in names

        async with admin_client as client:
            # First PUT: the tool is inactive, so convergence fails loud → 409.
            first = await client.put(f"/api/v1/skills/{skill_id}", json={"required_tools": [tool_name]})
            assert first.status_code == 409, first.text

            # The row was written before convergence, so it already stores the
            # new set — this is exactly what used to defeat the retry.
            persisted = await get_skill(db, skill_id, include_disabled=True)
            assert persisted.required_tools == frozenset({tool_name})
            # The agent is untouched by the failed convergence.
            after_conflict = await _agent_tool_names(db, agent_id)
            assert tool_name not in after_conflict
            assert after_conflict == names

            # Admin activates the tool for the tenant, then re-PUTs the SAME set.
            await _set_tool_active(db, tool_id, True)
            retry = await client.put(f"/api/v1/skills/{skill_id}", json={"required_tools": [tool_name]})
            assert retry.status_code == 200, retry.text
            assert retry.json()["required_tools"] == [tool_name]

        # The same-value retry must have re-converged: the agent now holds the tool.
        converged = await _agent_tool_names(db, agent_id)
        assert tool_name in converged

        # And the skill renders in the agent's available-skills catalog.
        skill = await get_skill(db, skill_id, include_disabled=True)
        assert filter_skills_for_available_tools([skill], frozenset(converged)) == [skill]
    finally:
        await _delete_agent(db, agent_id)
        await _delete_skill(db, skill_id)
        await _delete_tool(db, tool_id)
