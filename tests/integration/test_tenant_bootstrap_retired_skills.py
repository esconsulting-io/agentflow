"""First-start upgrades retire removed system skills before validating dependencies."""

import json
import uuid

import pytest
from sqlalchemy import text

from agentflow_core.bootstrap.tenant_bootstrap import TenantBootstrapError, bootstrap_tenant
from agentflow_core.database.connection import get_database
from agentflow_core.skills.defaults import load_skill_defaults
from tests.fixtures.skills import build_skill_default

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.usefixtures("owned_tenant")]


async def _seed_assigned_skill(db, *, system: bool, required_tool: str) -> tuple[str, str]:
    agent_id, skill_id = str(uuid.uuid4()), str(uuid.uuid4())
    async with db.async_session_factory() as session:
        await session.execute(
            text("INSERT INTO agents (id, name, is_system_agent, archived_at) VALUES (:id, :name, false, NULL)"),
            {"id": agent_id, "name": f"Upgrade owner {agent_id}"},
        )
        await session.execute(
            text("""
                INSERT INTO skills (id, name, description, body, is_system_skill, available, archived_at,
                    required_tools)
                VALUES (CAST(:id AS uuid), :name, 'Upgrade fixture', 'Use the required tool.', :system, true, NULL,
                        CAST(:tools AS jsonb))
            """),
            {"id": skill_id, "name": f"upgrade-{skill_id}", "system": system, "tools": json.dumps([required_tool])},
        )
        await session.execute(
            text(
                "INSERT INTO agent_skills (agent_id, skill_id, archived_at) VALUES (:agent, CAST(:skill AS uuid), NULL)"
            ),
            {"agent": agent_id, "skill": skill_id},
        )
        await session.commit()
    return agent_id, skill_id


async def _assignment_state(db, agent_id: str, skill_id: str) -> tuple[bool, bool]:
    async with db.async_session_factory() as session:
        row = (
            await session.execute(
                text("""
                    SELECT (s.archived_at IS NULL), (a.archived_at IS NULL) FROM skills s
                    JOIN agent_skills a ON a.skill_id = s.id
                    WHERE a.agent_id = :agent AND s.id = CAST(:skill AS uuid)
                """),
                {"agent": agent_id, "skill": skill_id},
            )
        ).one()
    return tuple(row)


async def test_first_bootstrap_retires_removed_system_skill_and_preserves_tenant_skill():
    db = await get_database()
    removed = await _seed_assigned_skill(db, system=True, required_tool="removed_upgrade_tool")
    tenant = await _seed_assigned_skill(db, system=False, required_tool="load_skill")

    await bootstrap_tenant(db)

    assert await _assignment_state(db, *removed) == (False, False)
    assert await _assignment_state(db, *tenant) == (True, True)


@pytest.mark.parametrize("system", [False, True], ids=["tenant-owned", "still-shipped-system"])
async def test_bootstrap_rejects_missing_tool_for_a_skill_that_must_remain_active(monkeypatch, system):
    db = await get_database()
    agent_id, skill_id = await _seed_assigned_skill(db, system=system, required_tool="missing_current_tool")
    if system:
        defaults = load_skill_defaults()
        defaults.append(
            build_skill_default(
                id=skill_id,
                name=f"upgrade-{skill_id}",
                description="Upgrade fixture",
                body="Use the required tool.",
                required_tools=("missing_current_tool",),
            )
        )
        monkeypatch.setattr("agentflow_core.bootstrap.tenant_bootstrap.load_skill_defaults", lambda **_kwargs: defaults)

    with pytest.raises(TenantBootstrapError, match="Required tools are missing or unavailable: missing_current_tool"):
        await bootstrap_tenant(db)

    assert await _assignment_state(db, agent_id, skill_id) == (True, True)
