"""
Integration tests for agent database synchronization.

Verifies that agents are correctly synchronized between the application
and the database, with stable IDs from migration 002_seed_default_agents.
"""

import pytest

import os

from framework.database.connection import get_database

# Default agent IDs from migration 002_seed_default_agents
EXPECTED_DEFAULT_AGENTS = {
    "MainAgent": "314c9222-262c-4110-822f-f81e34b7859f",
    "MeetingsAgent": "038f1be6-fe25-4fc2-af2b-6c9666705ec1",
    "SalesforceAgent": "7fa82919-7a1f-4a8e-ab07-7ab97498d2ed",
    "WordOfTheDayAgent": "d7908fea-8020-4832-be39-7e329947662e",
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
        """
        Verify all default agents from migration 002 exist in database with correct IDs.

        This test ensures that migration 002_seed_default_agents.py successfully
        created the default agents with their stable, known IDs.
        """
        db = await get_database()
        assert db is not None, "Database should be configured"

        # Get all agents from database
        agents = await db.list_agents()
        agent_map = {agent.name: agent.agent_id for agent in agents}

        # Verify each expected agent exists with correct ID
        for name, expected_id in EXPECTED_DEFAULT_AGENTS.items():
            assert name in agent_map, f"Agent '{name}' should exist in database"
            assert agent_map[name] == expected_id, (
                f"Agent '{name}' should have ID '{expected_id}', " f"but has '{agent_map[name]}'"
            )

    @pytest.mark.asyncio
    async def test_all_default_agents_present(self):
        """Verify all 4 default agents are present in database."""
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
        ids_first = {agent.name: agent.agent_id for agent in agents_first}
        ids_second = {agent.name: agent.agent_id for agent in agents_second}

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
                assert agent.agent_id == expected_id, f"{name} should have ID {expected_id}, got {agent.agent_id}"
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
                assert agent.agent_id == agent_id

    @pytest.mark.asyncio
    async def test_migration_002_ran_successfully(self):
        """
        Verify migration 002 ran by checking agents exist.

        This test will fail if migration 002_seed_default_agents hasn't been run.
        """
        db = await get_database()
        agents = await db.list_agents()

        # Should have at least the 4 default agents
        assert len(agents) >= 4, (
            f"Should have at least 4 agents from migration 002, found {len(agents)}. "
            "Did you run migrations? (make db-migrate)"
        )

        # Check all default agents exist
        agent_names = {agent.name for agent in agents}
        missing = set(EXPECTED_DEFAULT_AGENTS.keys()) - agent_names

        assert not missing, (
            f"Missing default agents: {missing}. " "Migration 002_seed_default_agents may not have run successfully."
        )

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
        assert not old_uuid_file.exists() or ".deprecated" in str(
            old_uuid_file
        ), ".agent_uuids.json should not exist - database is source of truth"

        assert not old_config_file.exists() or ".deprecated" in str(
            old_config_file
        ), "config/agent_ids.json should not exist - database is source of truth"

        # Database should have the agents
        db = await get_database()
        agents = await db.list_agents()
        assert len(agents) >= 4, "Database should have default agents"
