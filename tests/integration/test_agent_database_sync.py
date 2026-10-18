"""Integration tests for agent database synchronization.

Verifies the system agents declared in `agents/` are mirrored into the
database with their stable decorator-supplied IDs.
"""

import os

import pytest

from framework.database.connection import get_database

EXPECTED_CORE_AGENTS = {
    "ArtifactAuthorAgent": "5b1f3a7c-9d2e-4e62-9a31-7f7b9d4a1c20",
    "MainAgent": "314c9222-262c-4110-822f-f81e34b7859f",
    "ResourceAuthorAgent": "3795144a-9d91-47b2-a5f0-928f82a9fd21",
    "ResearchAgent": "3f26857d-3c31-46ee-aabb-c48cc1738f95",
    "ModelCouncilAgent": "c0dec0de-dead-beef-cafe-5ed1c0de0001",
    "EvaluationJudgeAgent": "e1a1f5f0-7f30-4d2b-8fc6-2b8c8e0d1b2a",
    "SlackAgent": "67029aec-da5c-4895-8855-0bb6a725c503",
    "DefaultSubAgent": "bb51bde8-27ee-42fe-bf31-477315067b8f",
}
EXTENSION_OWNED_AGENTS = {"RecordsAgent", "TasksAgent"}


@pytest.mark.integration
@pytest.mark.database
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
class TestAgentDatabaseSync:
    """Test suite for agent database synchronization."""

    @pytest.mark.asyncio
    async def test_system_agent_catalog_and_lookup_contract(self):
        """Verify the exact core catalog and both persisted lookup paths."""
        db = await get_database()
        assert db is not None, "Database should be configured"

        agents = await db.list_agents(limit=None)
        system_agent_ids = {agent.name: agent.id for agent in agents if agent.is_system_agent}
        assert system_agent_ids == EXPECTED_CORE_AGENTS

        for name, expected_id in EXPECTED_CORE_AGENTS.items():
            by_name = await db.get_agent_by_name(name)
            by_id = await db.get_agent(expected_id)
            assert by_name is not None, f"System agent '{name}' is missing from name lookup"
            assert by_id is not None, f"System agent '{name}' is missing from ID lookup"
            assert (by_name.name, by_name.id, by_name.is_system_agent) == (name, expected_id, True)
            assert (by_id.name, by_id.id, by_id.is_system_agent) == (name, expected_id, True)

    @pytest.mark.asyncio
    async def test_extension_owned_agents_are_not_seeded_by_core(self):
        """Verify core convergence removes system rows for extension-owned agents."""
        db = await get_database()
        agents = await db.list_agents(limit=None, active_only=False)

        seeded_extension_agents = EXTENSION_OWNED_AGENTS & {agent.name for agent in agents}
        assert not seeded_extension_agents, f"Extension-owned agents seeded by core: {seeded_extension_agents}"
