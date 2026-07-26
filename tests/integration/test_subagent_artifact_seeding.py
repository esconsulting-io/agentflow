"""Real-DB coverage for sub-agent artifact assignment at creation."""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import text

from framework.artifacts.defaults import (
    artifact_id_for,
    default_artifact_ids_for_ui_agents,
)
from framework.database.connection import close_database, get_database, set_current_tenant
from framework.services.subagent_service import SubAgentService

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
        reason="DATABASE_URL or TENANT required",
    ),
]

TENANT = os.getenv("TENANT", "syncly")
_DEFAULT_ARTIFACT_IDS = set(default_artifact_ids_for_ui_agents())


async def _first_active_parent_agent_id(db) -> str:
    async with db.async_session_factory() as session:
        row = (
            await session.execute(text("SELECT id FROM agents WHERE is_active = true ORDER BY created_at LIMIT 1"))
        ).first()
    if row is None:
        pytest.skip("tenant has no active agent to use as sub-agent parent")
    return row.id


@pytest.mark.asyncio
async def test_create_sub_agent_persists_exact_artifact_selection() -> None:
    set_current_tenant(TENANT)
    db = None
    created_ids: list[str] = []
    try:
        db = await get_database()
        parent_id = await _first_active_parent_agent_id(db)
        selected = artifact_id_for("draft_email")
        cases = (
            ("defaults", {}, _DEFAULT_ARTIFACT_IDS, "system_default"),
            ("subset", {"artifact_ids": [selected]}, {selected}, "user"),
            ("empty", {"artifact_ids": []}, set(), None),
        )

        for label, resource_args, expected, expected_source in cases:
            created = await SubAgentService.create_sub_agent(
                parent_agent_id=parent_id,
                user_id="artifact-assignment-integration-test",
                name=f"Artifact {label} {uuid.uuid4().hex}",
                description="temporary integration-test sub-agent",
                **resource_args,
            )
            created_ids.append(created.id)
            assert set(await db.get_artifacts(created.id)) == expected
            async with db.async_session_factory() as session:
                sources = set(
                    (
                        await session.execute(
                            text(
                                "SELECT assignment_source FROM agent_artifacts "
                                "WHERE agent_id = :agent_id AND is_active = true"
                            ),
                            {"agent_id": created.id},
                        )
                    ).scalars()
                )
            assert sources == ({expected_source} if expected_source is not None else set())

        assert _DEFAULT_ARTIFACT_IDS
        assert artifact_id_for("python_execution_result") not in _DEFAULT_ARTIFACT_IDS
    finally:
        if db is not None:
            for agent_id in created_ids:
                await db.delete_agent(agent_id)
        await close_database()
