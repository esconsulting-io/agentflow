"""Real-DB coverage for sub-agent artifact assignment at creation."""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import text

from framework.agents.configuration_service import AgentConfigurationService
from framework.agents.new_agent_template import default_artifact_ids_for_new_agents
from framework.artifacts.defaults import artifact_id_for
from framework.catalog_authoring.agent_catalog_store import AgentCatalogStore
from framework.database.agent_assignment_store import AgentAssignmentStore
from framework.database.connection import close_database, get_database, set_current_tenant

pytestmark = [
    pytest.mark.integration,
]

TENANT = os.getenv("TENANT", "contoso")
_DEFAULT_ARTIFACT_IDS = set(default_artifact_ids_for_new_agents())


async def _first_active_parent_agent_id(db) -> str:
    async with db.async_session_factory() as session:
        row = (
            await session.execute(text("SELECT id FROM agents WHERE archived_at IS NULL ORDER BY created_at LIMIT 1"))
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
        selected = artifact_id_for("report")
        cases = (
            ("defaults", list(_DEFAULT_ARTIFACT_IDS), _DEFAULT_ARTIFACT_IDS),
            ("subset", [selected], {selected}),
            ("empty", [], set()),
        )

        for label, artifact_ids, expected in cases:
            created = await AgentConfigurationService.create_agent(
                user_id="artifact-assignment-integration-test",
                name=f"Artifact {label} {uuid.uuid4().hex}",
                description="temporary integration-test sub-agent",
                tool_ids=[],
                kb_ids=[],
                skill_ids=[],
                artifact_ids=artifact_ids,
                guardrail_ids=[],
                parent_ids=[parent_id],
            )
            created_ids.append(created.id)
            assert set(await AgentAssignmentStore(db).get_artifacts(created.id)) == expected
            async with db.async_session_factory() as session:
                sources = set(
                    (
                        await session.execute(
                            text(
                                "SELECT assignment_source FROM agent_artifacts WHERE agent_id = :agent_id AND "
                                "archived_at IS NULL"
                            ),
                            {"agent_id": created.id},
                        )
                    ).scalars()
                )
            assert sources == ({"user"} if expected else set())

        assert _DEFAULT_ARTIFACT_IDS
        assert artifact_id_for("python_execution_result") not in _DEFAULT_ARTIFACT_IDS
    finally:
        if db is not None:
            for agent_id in created_ids:
                await AgentCatalogStore(db).delete_agent(agent_id)
        await close_database()
