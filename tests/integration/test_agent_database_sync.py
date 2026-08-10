"""Integration tests for agent database synchronization.

Verifies the system agents declared in `agents/` are mirrored into the
database with their stable decorator-supplied IDs.
"""

import os

import pytest

from framework.database.connection import get_database

EXPECTED_CORE_AGENTS = {
    "MainAgent": "314c9222-262c-4110-822f-f81e34b7859f",
    "ResearchAgent": "3f26857d-3c31-46ee-aabb-c48cc1738f95",
    "ModelCouncilAgent": "c0dec0de-dead-beef-cafe-5ed1c0de0001",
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
    async def test_default_agents_exist_in_database(self):
        """Verify all expected system agents exist in database with their decorator-supplied IDs."""
        db = await get_database()
        assert db is not None, "Database should be configured"

        # Get all agents from database
        agents = await db.list_agents()
        agent_map = {agent.name: agent.id for agent in agents}

        # Verify each expected agent exists with correct ID
        for name, expected_id in EXPECTED_CORE_AGENTS.items():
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

        for expected_name in EXPECTED_CORE_AGENTS:
            assert expected_name in agent_names, f"{expected_name} should be in database"

    @pytest.mark.asyncio
    async def test_extension_owned_agents_are_not_seeded_by_core(self):
        """Verify core convergence removes system rows for extension-owned agents."""
        db = await get_database()
        agents = await db.list_agents()

        seeded_extension_agents = EXTENSION_OWNED_AGENTS & {agent.name for agent in agents}
        assert not seeded_extension_agents, f"Extension-owned agents seeded by core: {seeded_extension_agents}"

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

        for name, expected_id in EXPECTED_CORE_AGENTS.items():
            agent = await db.get_agent_by_name(name)

            # Agent might not exist if migration hasn't run
            if agent:
                assert agent.id == expected_id, f"{name} should have ID {expected_id}, got {agent.id}"
                assert agent.name == name

    @pytest.mark.asyncio
    async def test_agent_retrieval_by_id(self):
        """Test retrieving agents by ID returns correct names."""
        db = await get_database()

        for name, agent_id in EXPECTED_CORE_AGENTS.items():
            agent = await db.get_agent(agent_id)

            # Agent might not exist if migration hasn't run
            if agent:
                assert agent.name == name, f"Agent {agent_id} should be named {name}, got {agent.name}"
                assert agent.id == agent_id

    @pytest.mark.asyncio
    async def test_seeded_agents_present_after_bootstrap(self):
        """Verify catalog convergence populated every declared system agent."""
        db = await get_database()
        agents = await db.list_agents()

        expected = set(EXPECTED_CORE_AGENTS)
        assert len(agents) >= len(expected), (
            f"Should have at least {len(expected)} system agents, found {len(agents)}. Did you run `make sync-code`?"
        )

        agent_names = {agent.name for agent in agents}
        missing = expected - agent_names
        assert not missing, f"Missing system agents: {missing}. Run `make sync-code`."
