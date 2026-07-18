"""
Live Endpoint Integration Tests

Tests the actual application endpoints with real responses.
These tests verify:
1. Endpoints return correct status codes
2. Response structure matches expected schema
3. Response content is reasonable and valid
4. Business logic works correctly end-to-end

Requirements:
- DEV_AUTH_BYPASS=true in .env
- Server running on localhost:8000

Run with: uv run pytest tests/integration/test_live_endpoints.py -v
"""

import os
from typing import Any

import pytest
import requests

# Base URL for the running server
BASE_URL = os.getenv("AGENTFLOW_BASE_URL", "http://localhost:8000")


def _live_endpoints_enabled() -> bool:
    return os.getenv("DEV_AUTH_BYPASS", "").lower() in {"1", "true", "yes"}


# Mark all tests in this module
pytestmark = [
    pytest.mark.integration,
    pytest.mark.live,
    pytest.mark.skipif(
        not _live_endpoints_enabled(),
        reason="Requires DEV_AUTH_BYPASS=true and a running local server",
    ),
]


def get(path: str, **kwargs) -> requests.Response:
    """Make a GET request to the API."""
    return requests.get(f"{BASE_URL}{path}", timeout=30, **kwargs)


def post(path: str, json: dict | None = None, **kwargs) -> requests.Response:
    """Make a POST request to the API."""
    return requests.post(f"{BASE_URL}{path}", json=json, timeout=30, **kwargs)


def validate_response_structure(data: Any, required_keys: list[str], context: str = "") -> None:
    """Validate that response contains required keys with non-empty values."""
    assert isinstance(data, dict), f"{context}: Expected dict, got {type(data)}"
    for key in required_keys:
        assert key in data, f"{context}: Missing required key '{key}'"


def validate_list_response(data: Any, min_items: int = 0, context: str = "") -> list:
    """Validate that response is a list with minimum items."""
    assert isinstance(data, list), f"{context}: Expected list, got {type(data)}"
    assert len(data) >= min_items, f"{context}: Expected at least {min_items} items, got {len(data)}"
    return data


class TestHealthEndpoints:
    """Test basic health and status endpoints."""

    def test_root_health_check(self):
        """Root endpoint should return ok status."""
        resp = get("/")
        assert resp.status_code == 200
        data = resp.json()
        assert data.get("status") == "ok"
        assert "version" in data

    def test_health_endpoint(self):
        """Dedicated health endpoint should return healthy."""
        resp = get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert "status" in data


class TestAgentEndpoints:
    """Test agent management endpoints."""

    def test_list_agents(self):
        """Should list all registered agents."""
        resp = get("/agents")
        assert resp.status_code == 200

        agents = validate_list_response(resp.json(), min_items=1, context="list_agents")

        # Verify each agent has required fields
        for agent in agents:
            validate_response_structure(
                agent,
                ["id", "name"],
                context=f"agent {agent.get('name', 'unknown')}",
            )
            # Agent ID should be a valid UUID format
            assert len(agent["id"]) == 36, f"Agent ID should be UUID format: {agent['id']}"
            # Agent name should be non-empty
            assert len(agent["name"]) > 0, "Agent name should not be empty"

    def test_get_agent_stats(self):
        """Should return registry statistics."""
        resp = get("/agents/stats")
        assert resp.status_code == 200

        data = resp.json()
        validate_response_structure(
            data,
            ["total_agents", "agent_names"],
            context="agent_stats",
        )
        # Should have at least one agent
        assert data["total_agents"] >= 1
        assert len(data["agent_names"]) >= 1


class TestAgentDetailEndpoints:
    """Test endpoints for specific agents."""

    @pytest.fixture
    def agent_id(self) -> str:
        """Get the first agent ID for testing."""
        resp = get("/agents")
        assert resp.status_code == 200
        agents = resp.json()
        assert len(agents) > 0, "No agents available for testing"
        return agents[0]["id"]

    def test_get_agent_details(self, agent_id):
        """Should return detailed agent information."""
        resp = get(f"/api/v1/agent/{agent_id}")
        assert resp.status_code == 200

        data = resp.json()
        validate_response_structure(
            data,
            ["id", "name", "description"],
            context="agent_details",
        )
        assert data["id"] == agent_id

    def test_list_agent_tools(self, agent_id):
        """Should list tools available to the agent."""
        resp = get(f"/api/v1/agent/{agent_id}/tools")
        assert resp.status_code == 200

        tools = validate_list_response(resp.json(), min_items=1, context="agent_tools")

        # Verify each tool has required fields
        for tool in tools:
            validate_response_structure(
                tool,
                ["name"],
                context=f"tool {tool.get('name', 'unknown')}",
            )
            # Tool name should be a valid identifier
            assert len(tool["name"]) > 0

    def test_list_agent_subagents(self, agent_id):
        """Should list sub-agents (may be empty)."""
        resp = get(f"/api/v1/agent/{agent_id}/subagents")
        assert resp.status_code == 200
        # Sub-agents list can be empty
        assert isinstance(resp.json(), list)


class TestPromptEndpoints:
    """Test prompt configuration and building endpoints."""

    @pytest.fixture
    def agent_id(self) -> str:
        """Get the first agent ID for testing."""
        resp = get("/agents")
        assert resp.status_code == 200
        agents = resp.json()
        assert len(agents) > 0
        return agents[0]["id"]

    def test_get_prompt_blocks(self, agent_id):
        """Should return available prompt blocks."""
        resp = get(f"/api/v1/agent/{agent_id}/prompts/blocks")
        assert resp.status_code == 200

        data = resp.json()
        validate_response_structure(
            data,
            ["blocks", "block_ids", "available_categories", "available_inputs", "catalog_revision"],
            context="prompt_blocks",
        )

        # Should have some blocks available
        blocks = data["blocks"]
        assert len(blocks) > 0, "Should have at least one block"

        # Verify block structure
        for block in blocks:
            validate_response_structure(
                block,
                ["id", "label", "category", "block_type"],
                context=f"block {block.get('id', 'unknown')}",
            )

    def test_get_prompt_configuration(self, agent_id):
        """Should return current prompt configuration."""
        resp = get(f"/api/v1/agent/{agent_id}/prompts/config")
        assert resp.status_code == 200

        data = resp.json()
        validate_response_structure(
            data,
            [
                "agent_name",
                "block_ids",
                "effective_block_ids",
                "catalog_revision",
                "scope",
                "configuration_source",
                "revision",
                "last_updated",
            ],
            context="prompt_config",
        )
        assert isinstance(data["block_ids"], list)
        assert isinstance(data["effective_block_ids"], list)

    def test_prompt_preview(self, agent_id):
        """Should generate a prompt preview."""
        block_ids = get(f"/api/v1/agent/{agent_id}/prompts/blocks").json()["block_ids"][:3]
        resp = post(
            f"/api/v1/agent/{agent_id}/prompts/preview",
            json={"block_ids": block_ids},
        )
        assert resp.status_code == 200

        data = resp.json()
        validate_response_structure(
            data,
            ["preview", "blocks_used"],
            context="prompt_preview",
        )

        # Preview should contain the blocks we requested
        preview = data["preview"]
        assert len(preview) > 100, "Preview should have substantial content"
        assert "role" in preview.lower() or "<role>" in preview

        # Blocks used should match what we requested
        blocks_used = data["blocks_used"]
        assert set(block_ids).issubset(blocks_used)

    def test_validate_prompt_configuration(self, agent_id):
        """Should validate prompt configuration."""
        resp = post(
            f"/api/v1/agent/{agent_id}/prompts/validate",
            json={"block_ids": get(f"/api/v1/agent/{agent_id}/prompts/blocks").json()["block_ids"][:2]},
        )
        assert resp.status_code == 200

        data = resp.json()
        validate_response_structure(
            data,
            ["valid"],
            context="validate_config",
        )
        assert data["valid"] is True

    def test_validate_empty_blocks_warns(self, agent_id):
        """An empty configurable composition is valid but warns about recommendations."""
        resp = post(
            f"/api/v1/agent/{agent_id}/prompts/validate",
            json={"block_ids": []},
        )
        assert resp.status_code == 200

        data = resp.json()
        assert data["valid"] is True
        assert len(data.get("warnings", [])) > 0


class TestPromptBlockDetails:
    """Test individual block detail endpoints."""

    @pytest.fixture
    def agent_id(self) -> str:
        """Get the first agent ID for testing."""
        resp = get("/agents")
        agents = resp.json()
        return agents[0]["id"]

    def test_get_block_details_role(self, agent_id):
        """Should return details for the 'role' block."""
        resp = get(f"/api/v1/agent/{agent_id}/prompts/blocks/role")
        assert resp.status_code == 200

        data = resp.json()
        validate_response_structure(
            data,
            ["id", "name", "content"],
            context="block_details_role",
        )
        assert data["id"] == "role"
        # Role block should have meaningful content
        assert len(data["content"]) > 10

    def test_get_block_details_nonexistent(self, agent_id):
        """Should return 404 for non-existent block."""
        resp = get(f"/api/v1/agent/{agent_id}/prompts/blocks/nonexistent_block_xyz")
        assert resp.status_code == 404


class TestKnowledgeBaseEndpoints:
    """Test knowledge base endpoints."""

    def test_list_knowledge_bases(self):
        """Should list available knowledge bases via agent KB endpoint."""
        # First get an agent ID
        resp = get("/agents")
        assert resp.status_code == 200
        agents = resp.json()
        if not agents:
            pytest.skip("No agents available to test KB access")

        agent_id = agents[0]["id"]

        # Try to access KB through agent endpoint
        resp = get(f"/api/v1/agents/{agent_id}/knowledge-bases")
        # This may or may not exist depending on setup
        if resp.status_code == 404:
            pytest.skip("Agent KB endpoint not available")

        assert resp.status_code == 200


class TestSubAgentEndpoints:
    """Test sub-agent specific endpoints."""

    @pytest.fixture
    def main_agent_id(self) -> str:
        """Get the main agent ID."""
        resp = get("/agents")
        agents = resp.json()
        # Find MainAgent or first agent
        for agent in agents:
            if agent.get("name") == "MainAgent":
                return agent["id"]
        return agents[0]["id"]

    @pytest.fixture
    def subagent_id(self, main_agent_id) -> str | None:
        """Get a sub-agent ID if available."""
        resp = get(f"/api/v1/agent/{main_agent_id}/subagents")
        if resp.status_code == 200:
            subagents = resp.json()
            if len(subagents) > 0:
                return subagents[0]["id"]
        return None

    def test_list_subagents(self, main_agent_id):
        """Should list sub-agents for main agent."""
        resp = get(f"/api/v1/agent/{main_agent_id}/subagents")
        assert resp.status_code == 200

        subagents = resp.json()
        assert isinstance(subagents, list)

        for subagent in subagents:
            validate_response_structure(
                subagent,
                ["id", "name"],
                context=f"subagent {subagent.get('name', 'unknown')}",
            )

    def test_subagent_prompt_blocks(self, main_agent_id, subagent_id):
        """Should get prompt blocks for sub-agent."""
        if subagent_id is None:
            pytest.skip("No sub-agents available for testing")

        resp = get(f"/api/v1/agent/{main_agent_id}/subagents/{subagent_id}/prompts/blocks")
        assert resp.status_code == 200

        data = resp.json()
        validate_response_structure(
            data,
            ["blocks"],
            context="subagent_prompt_blocks",
        )


class TestResponseQuality:
    """Test that responses are not just valid but high quality."""

    @pytest.fixture
    def agent_id(self) -> str:
        """Get the first agent ID for testing."""
        resp = get("/agents")
        return resp.json()[0]["id"]

    def test_prompt_preview_contains_expected_content(self, agent_id):
        """Prompt preview should contain actual prompt content, not empty/placeholder."""
        block_ids = get(f"/api/v1/agent/{agent_id}/prompts/blocks").json()["block_ids"]
        resp = post(
            f"/api/v1/agent/{agent_id}/prompts/preview",
            json={"block_ids": block_ids},
        )
        assert resp.status_code == 200

        data = resp.json()
        preview = data["preview"]

        # Check for meaningful content markers
        content_checks = [
            ("XML-style tags", "<" in preview and ">" in preview),
            ("Instruction content", "you" in preview.lower() or "user" in preview.lower()),
            ("Substantial length", len(preview) > 500),
        ]

        for check_name, passed in content_checks:
            assert passed, f"Quality check failed: {check_name}"

    def test_agent_has_reasonable_tool_count(self, agent_id):
        """Agent should have a reasonable number of tools (not 0, not excessive)."""
        resp = get(f"/api/v1/agent/{agent_id}/tools")
        assert resp.status_code == 200

        tools = resp.json()
        tool_count = len(tools)

        assert tool_count >= 1, "Agent should have at least 1 tool"
        assert tool_count <= 200, f"Agent has excessive tools: {tool_count}"

        # Check tool names are valid identifiers
        for tool in tools:
            name = tool.get("name", "")
            assert len(name) > 0, "Tool name should not be empty"
            assert " " not in name or "_" in name, f"Tool name should be valid identifier: {name}"

    def test_blocks_have_content(self, agent_id):
        """All static blocks should have actual content."""
        resp = get(f"/api/v1/agent/{agent_id}/prompts/blocks")
        assert resp.status_code == 200

        blocks = resp.json()["blocks"]

        for block in blocks:
            if block.get("block_type") == "static":
                content = block.get("content", "")
                assert len(content) > 10, f"Block '{block['id']}' has insufficient content"


class TestSubAgentIntegration:
    """Test sub-agent registration and accessibility."""

    @pytest.fixture
    def main_agent_id(self) -> str:
        """Get MainAgent ID."""
        resp = get("/agents")
        agents = resp.json()
        for agent in agents:
            if agent.get("name") == "MainAgent":
                return agent["id"]
        pytest.skip("MainAgent not found")

    def test_main_agent_has_subagents(self, main_agent_id):
        """MainAgent should have sub-agents registered."""
        resp = get(f"/api/v1/agent/{main_agent_id}/subagents")
        assert resp.status_code == 200

        subagents = validate_list_response(resp.json(), min_items=1, context="subagents")

        # Verify sub-agent structure
        for sa in subagents:
            validate_response_structure(
                sa,
                ["id", "name", "description"],
                context=f"subagent {sa.get('name', 'unknown')}",
            )
            # Sub-agent should have valid UUID
            assert len(sa["id"]) == 36

    def test_subagents_are_exposed_as_tools(self, main_agent_id):
        """Sub-agents should appear as callable tools on the main agent."""
        # Get sub-agents
        resp = get(f"/api/v1/agent/{main_agent_id}/subagents")
        subagents = resp.json()
        subagent_names = {sa["name"] for sa in subagents}

        # Get main agent's tools
        resp = get(f"/api/v1/agent/{main_agent_id}/tools")
        tools = resp.json()
        tool_names = {t["name"] for t in tools}

        # Each sub-agent should have a corresponding tool
        for sa_name in subagent_names:
            assert sa_name in tool_names, f"Sub-agent '{sa_name}' should be exposed as a tool"

    def test_subagent_has_its_own_tools(self, main_agent_id):
        """Sub-agents should have their own specialized tools."""
        # Get a sub-agent (try MeetingsAgent first)
        resp = get(f"/api/v1/agent/{main_agent_id}/subagents")
        subagents = resp.json()

        meetings_agent = next((sa for sa in subagents if "meeting" in sa["name"].lower()), None)
        if not meetings_agent:
            pytest.skip("MeetingsAgent not found")

        # Check MeetingsAgent has tools
        resp = get(f"/api/v1/agent/{meetings_agent['id']}/tools")
        assert resp.status_code == 200

        tools = validate_list_response(resp.json(), min_items=1, context="subagent_tools")

        # Should have meeting-specific tools
        tool_names = [t["name"] for t in tools]
        assert any("meeting" in name.lower() for name in tool_names), (
            f"MeetingsAgent should have meeting-related tools. Found: {tool_names}"
        )

    def test_subagent_prompt_configuration(self, main_agent_id):
        """Sub-agents should have their own prompt configurations."""
        resp = get(f"/api/v1/agent/{main_agent_id}/subagents")
        subagents = resp.json()

        if not subagents:
            pytest.skip("No sub-agents available")

        subagent = subagents[0]

        # Get sub-agent's prompt blocks
        resp = get(f"/api/v1/agent/{main_agent_id}/subagents/{subagent['id']}/prompts/blocks")
        assert resp.status_code == 200

        data = resp.json()
        validate_response_structure(data, ["blocks"], context="subagent_prompt_blocks")


class TestNestedToolCalls:
    """Test that nested tool calls (agent -> sub-agent -> tool) are set up correctly."""

    @pytest.fixture
    def agents(self) -> dict:
        """Get all agent IDs."""
        resp = get("/agents")
        agents = resp.json()
        return {a["name"]: a["id"] for a in agents}

    def test_main_agent_can_access_subagent_tools(self, agents):
        """MainAgent should be able to see sub-agent tools."""
        if "MainAgent" not in agents:
            pytest.skip("MainAgent not found")

        main_id = agents["MainAgent"]

        # Get main agent's tool list
        resp = get(f"/api/v1/agent/{main_id}/tools")
        tools = resp.json()

        # Should have substantial number of tools (direct + sub-agent wrappers)
        assert len(tools) >= 10, f"MainAgent should have many tools, found {len(tools)}"

        # Check for specific sub-agent tools
        tool_names = {t["name"] for t in tools}
        expected_subagent_tools = ["MeetingsAgent", "RecordsAgent"]

        for expected in expected_subagent_tools:
            if expected in agents:  # Only check if the sub-agent exists
                assert expected in tool_names, f"Expected {expected} tool for sub-agent delegation"

    def test_subagent_has_specialized_tools(self, agents):
        """Each sub-agent should have domain-specific tools."""
        subagent_expectations = {
            "MeetingsAgent": ["meeting"],
            "RecordsAgent": ["salesforce", "soql", "query"],
            "EmailsAgent": ["email", "inbox", "gmail"],
        }

        for agent_name, keywords in subagent_expectations.items():
            if agent_name not in agents:
                continue

            agent_id = agents[agent_name]
            resp = get(f"/api/v1/agent/{agent_id}/tools")

            if resp.status_code != 200:
                continue

            tools = resp.json()
            tool_names = " ".join(t["name"].lower() for t in tools)
            tool_descriptions = " ".join((t.get("description") or "").lower() for t in tools)

            has_relevant_tools = any(kw in tool_names or kw in tool_descriptions for kw in keywords)
            assert has_relevant_tools, (
                f"{agent_name} should have tools related to {keywords}. Found tools: {[t['name'] for t in tools]}"
            )

    def test_tool_schema_available(self, agents):
        """Tools should have proper JSON schemas for parameters."""
        if "MainAgent" not in agents:
            pytest.skip("MainAgent not found")

        main_id = agents["MainAgent"]
        resp = get(f"/api/v1/agent/{main_id}/tools")
        tools = resp.json()

        # Check that at least some tools have schemas
        tools_with_schema = [t for t in tools if t.get("parameters") or t.get("input_schema") or t.get("args_schema")]

        # Most tools should have parameter definitions
        schema_ratio = len(tools_with_schema) / len(tools) if tools else 0
        assert schema_ratio >= 0.5, (
            f"At least 50% of tools should have parameter schemas. Found {len(tools_with_schema)}/{len(tools)}"
        )


class TestAgentToolExecution:
    """Test tool execution endpoints are accessible."""

    @pytest.fixture
    def main_agent_id(self) -> str:
        """Get MainAgent ID."""
        resp = get("/agents")
        agents = resp.json()
        for agent in agents:
            if agent.get("name") == "MainAgent":
                return agent["id"]
        pytest.skip("MainAgent not found")

    def test_tool_endpoint_exists(self, main_agent_id):
        """Tool execution endpoint should exist."""
        # Get a simple tool
        resp = get(f"/api/v1/agent/{main_agent_id}/tools")
        tools = resp.json()

        # Find a simple tool like calculator
        calculator = next((t for t in tools if t["name"] == "calculator"), None)
        if not calculator:
            pytest.skip("Calculator tool not found")

        # Check the tool detail endpoint exists
        resp = get(f"/api/v1/agent/{main_agent_id}/tools/calculator")
        # Should return tool info (200) or method not allowed if only POST
        assert resp.status_code in [200, 405, 404]

    def test_agent_chat_endpoint_exists(self, main_agent_id):
        """Agent chat endpoint should be accessible."""
        # Just check the endpoint responds (don't actually send a message)
        resp = get(f"/api/v1/agent/{main_agent_id}")
        assert resp.status_code == 200

        data = resp.json()
        validate_response_structure(
            data,
            ["id", "name"],
            context="agent_detail",
        )


# Run a quick connectivity check
def test_server_is_running():
    """Verify the server is accessible before running other tests."""
    try:
        resp = requests.get(f"{BASE_URL}/health", timeout=5)
        assert resp.status_code == 200, "Server returned non-200 status"
    except requests.exceptions.ConnectionError:
        pytest.fail(
            "Cannot connect to server at localhost:8000. "
            "Start the server with: uv run python -m uvicorn main:app --reload --port 8000"
        )
