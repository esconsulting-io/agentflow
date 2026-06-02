"""Integration tests for agent database synchronization.

Verifies the system agents declared in `agents/` are mirrored into the
database with their stable decorator-supplied IDs.
"""

import os

import pytest

from framework.database.connection import get_database

EXPECTED_DEFAULT_AGENTS = {
    "MainAgent": "314c9222-262c-4110-822f-f81e34b7859f",
    "MeetingsAgent": "038f1be6-fe25-4fc2-af2b-6c9666705ec1",
    "RecordsAgent": "beab2b99-2910-41b1-ac20-d97128819c39",
    "TasksAgent": "962341f9-0471-476f-84dd-3e3bd3c32cb0",
    "ResearchAgent": "3f26857d-3c31-46ee-aabb-c48cc1738f95",
    "EmailsAgent": "a8f3c521-9d4e-4f2a-b8c7-1e6d5a4b9f3c",
    "ModelCouncilAgent": "c0dec0de-dead-beef-cafe-5ed1c0de0001",
}


@pytest.mark.integration
@pytest.mark.database
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
class TestAgentDatabaseSync:
    """Test suite for agent database synchronization."""

    @pytest.mark.asyncio
    async def test_default_agents_exist_in_database(self):
        """Verify all expected system agents exist in database with their decorator-supplied IDs."""
        db = await get_database()
        assert db is not None, "Database should be configured"

        # Get all agents from database
        agents = await db.list_agents()
        agent_map = {agent.name: agent.id for agent in agents}

        # Verify each expected agent exists with correct ID
        for name, expected_id in EXPECTED_DEFAULT_AGENTS.items():
            assert name in agent_map, f"Agent '{name}' should exist in database"
            assert agent_map[name] == expected_id, (
                f"Agent '{name}' should have ID '{expected_id}', but has '{agent_map[name]}'"
            )

    @pytest.mark.asyncio
    async def test_all_default_agents_present(self):
        """Verify every declared system agent is present in the database."""
        db = await get_database()
        agents = await db.list_agents()

        agent_names = {agent.name for agent in agents}

        for expected_name in EXPECTED_DEFAULT_AGENTS:
            assert expected_name in agent_names, f"{expected_name} should be in database"

    @pytest.mark.asyncio
    async def test_agent_ids_are_stable(self):
        """
        Verify agent IDs don't change across database queries.

        This ensures the migration properly set up stable IDs.
        """
        db = await get_database()

        # Query agents twice
        agents_first = await db.list_agents()
        agents_second = await db.list_agents()

        # Build ID maps
        ids_first = {agent.name: agent.id for agent in agents_first}
        ids_second = {agent.name: agent.id for agent in agents_second}

        # IDs should be identical across queries
        assert ids_first == ids_second, "Agent IDs should be stable across queries"

    @pytest.mark.asyncio
    async def test_agent_retrieval_by_name(self):
        """Test retrieving agents by name returns correct IDs."""
        db = await get_database()

        for name, expected_id in EXPECTED_DEFAULT_AGENTS.items():
            agent = await db.get_agent_by_name(name)

            # Agent might not exist if migration hasn't run
            if agent:
                assert agent.id == expected_id, f"{name} should have ID {expected_id}, got {agent.id}"
                assert agent.name == name

    @pytest.mark.asyncio
    async def test_agent_retrieval_by_id(self):
        """Test retrieving agents by ID returns correct names."""
        db = await get_database()

        for name, agent_id in EXPECTED_DEFAULT_AGENTS.items():
            agent = await db.get_agent(agent_id)

            # Agent might not exist if migration hasn't run
            if agent:
                assert agent.name == name, f"Agent {agent_id} should be named {name}, got {agent.name}"
                assert agent.id == agent_id

    @pytest.mark.asyncio
    async def test_seeded_agents_present_after_bootstrap(self):
        """Verify the seed-system-agents step populated every declared system agent."""
        db = await get_database()
        agents = await db.list_agents()

        expected = set(EXPECTED_DEFAULT_AGENTS.keys())
        assert len(agents) >= len(expected), (
            f"Should have at least {len(expected)} system agents, found {len(agents)}. "
            "Did you run scripts/seed_system_agents.py?"
        )

        agent_names = {agent.name for agent in agents}
        missing = expected - agent_names
        assert not missing, f"Missing system agents: {missing}. Run scripts/seed_system_agents.py."

    @pytest.mark.asyncio
    async def test_database_is_source_of_truth(self):
        """
        Verify database is the source of truth for agent IDs (not JSON files).

        This test ensures the old .agent_uuids.json and config/agent_ids.json
        systems have been fully replaced by database storage.
        """
        from pathlib import Path

        # These files should NOT exist (replaced by database)
        old_uuid_file = Path(".agent_uuids.json")
        old_config_file = Path("config/agent_ids.json")

        # Allow .deprecated versions but not active ones
        assert not old_uuid_file.exists() or ".deprecated" in str(old_uuid_file), (
            ".agent_uuids.json should not exist - database is source of truth"
        )

        assert not old_config_file.exists() or ".deprecated" in str(old_config_file), (
            "config/agent_ids.json should not exist - database is source of truth"
        )

        # Database should have the agents
        db = await get_database()
        agents = await db.list_agents()
        assert len(agents) >= len(EXPECTED_DEFAULT_AGENTS), "Database should have all declared system agents"
