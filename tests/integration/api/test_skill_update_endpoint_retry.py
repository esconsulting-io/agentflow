"""Requirement edits, files, revision and consumer grants commit or roll back together.

The real PATCH path must return 409 without persisting a partial skill definition
when a required tool is unavailable. After activation the same request succeeds;
a later same-value request also repairs a missing managed assignment.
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
from framework.skills import filter_skills_for_runtime, get_skill_by_id
from framework.tools.catalog import SKILL_LOADER_TOOL_NAME
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

TENANT = os.getenv("TENANT", "contoso")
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
    # Exercise the existing development-only admin bypass.
    app.dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("dev|local-dev-user"),
        email="admin@example.com",
        tenant_name=TENANT,
        principal_type="user",
        token_scopes=[],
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
                    "WHERE at.agent_id = :agent_id AND at.is_active = true "
                    "AND t.available = true AND t.archived_at IS NULL"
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
                "INSERT INTO tools (id, name, description, source, available) "
                "VALUES (gen_random_uuid(), :name, :description, 'system', true) "
                "ON CONFLICT (name) DO UPDATE SET available = true, archived_at = NULL"
            ),
            {"name": name, "description": "skill loader (integration-test seed)"},
        )
        await session.commit()


async def _create_unavailable_tool(db, name: str) -> str:
    async with db.async_session_factory() as session:
        row = (
            await session.execute(
                text(
                    "INSERT INTO tools (id, name, description, source, available) "
                    "VALUES (gen_random_uuid(), :name, :description, 'custom', false) "
                    "RETURNING id::text AS id"
                ),
                {"name": name, "description": "temporary retry-test tool"},
            )
        ).one()
        await session.commit()
    return str(row.id)


async def _set_tool_available(db, tool_id: str, available: bool) -> None:
    async with db.async_session_factory() as session:
        await session.execute(
            text("UPDATE tools SET available = :available WHERE id = CAST(:id AS uuid)"),
            {"available": available, "id": tool_id},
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
async def test_requirement_conflict_rolls_back_skill_files_and_agents_then_retry_converges(admin_client):
    db = await get_database()

    tool_name = f"retry-tool-{uuid.uuid4().hex[:16]}"
    tool_id = await _create_unavailable_tool(db, tool_name)

    skill_row = await db.create_db_skill(
        name=f"retry-skill-{uuid.uuid4().hex[:16]}",
        description="temporary retry-test skill",
        body="# Instructions",
        files={"old.md": "original support file"},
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
            initial = await get_skill_by_id(db, uuid.UUID(skill_id), include_unavailable=True)
            payload = {
                "required_tools": [tool_name],
                "body": "# New instructions",
                "files": {"new.md": "replacement support file"},
                "delete_files": ["old.md"],
                "expected_revision": initial.revision,
            }
            first = await client.patch(f"/api/v1/skills/{skill_id}", json=payload)
            assert first.status_code == 409
            assert first.json() == {
                "request_id": first.headers["X-Request-ID"],
                "code": "required_tool_conflict",
                "message": f"Required tools are missing or unavailable: {tool_name}",
                "details": None,
            }
            persisted = await get_skill_by_id(db, uuid.UUID(skill_id), include_unavailable=True)
            assert persisted.required_tools == frozenset()
            assert persisted.body == "# Instructions"
            assert persisted.revision == initial.revision
            async with db.async_session_factory() as session:
                assert (
                    await session.execute(
                        text("SELECT path,content FROM skill_files WHERE skill_id=CAST(:id AS uuid) ORDER BY path"),
                        {"id": skill_id},
                    )
                ).all() == [("old.md", "original support file")]
            assert await _agent_tool_names(db, agent_id) == names
            await _set_tool_available(db, tool_id, True)
            retry = await client.patch(f"/api/v1/skills/{skill_id}", json=payload)
            assert retry.status_code == 200
            assert retry.json()["required_tools"] == [tool_name]
            persisted = await get_skill_by_id(db, uuid.UUID(skill_id), include_unavailable=True)
            assert persisted.body == "# New instructions"
            assert persisted.revision == initial.revision + 1
            async with db.async_session_factory() as session:
                assert (
                    await session.execute(
                        text("SELECT path,content FROM skill_files WHERE skill_id=CAST(:id AS uuid) ORDER BY path"),
                        {"id": skill_id},
                    )
                ).all() == [("new.md", "replacement support file")]
                await session.execute(
                    text("DELETE FROM agent_tools WHERE agent_id=:agent AND tool_id=CAST(:tool AS uuid)"),
                    {"agent": agent_id, "tool": tool_id},
                )
                await session.commit()
            assert tool_name not in await _agent_tool_names(db, agent_id)
            repair = await client.patch(f"/api/v1/skills/{skill_id}", json={"required_tools": [tool_name]})
            assert repair.status_code == 200
        converged = await _agent_tool_names(db, agent_id)
        assert tool_name in converged

        # And the skill renders in the agent's available-skills catalog.
        skill = await get_skill_by_id(db, uuid.UUID(skill_id), include_unavailable=True)
        assert filter_skills_for_runtime([skill], frozenset(converged)) == [skill]
    finally:
        await _delete_agent(db, agent_id)
        await _delete_skill(db, skill_id)
        await _delete_tool(db, tool_id)
