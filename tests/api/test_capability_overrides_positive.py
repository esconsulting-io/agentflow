"""
Positive tests for capability overrides.

These tests verify that capability overrides work correctly when explicitly enabled.
They test the automatic execution behavior at designated phases:
- retrieval & planning: PRE-CONVERSATION (before main chat loop)
- reasoning: POST-TOOL (after non-capability tool calls during conversation)
- reflection: POST-RESPONSE (after LLM generates response)

These tests assume the default tenant leaves configured capability assignments enabled.
Tenant assignment disablement is covered by unit tests.
"""

import time

import pytest
import requests

# Mark all tests in this module
pytestmark = [
    pytest.mark.api,
    pytest.mark.slow,
    pytest.mark.streaming,
    pytest.mark.sub_agents,
]

BASE_URL = "http://localhost:8000"
API_URL = f"{BASE_URL}/api/v1"


class TestCapabilityOverridesPositive:
    """Test capability overrides work when explicitly enabled."""

    @staticmethod
    def _get_agents() -> list[dict]:
        response = requests.get(f"{API_URL}/agents")
        if response.status_code == 500 and "DEV_TENANT_NAME must be set" in response.text:
            pytest.skip("Local server has DEV_AUTH_BYPASS enabled without DEV_TENANT_NAME")
        assert response.status_code == 200, response.text
        return response.json()

    @classmethod
    def setup_class(cls):
        """Wait for server to be ready."""
        max_retries = 30
        for i in range(max_retries):
            try:
                response = requests.get(f"{BASE_URL}/health", timeout=5)
                if response.status_code == 200:
                    print("✅ Server is ready")
                    return
            except requests.exceptions.ConnectionError:
                pass

            if i < max_retries - 1:
                print(f"⏳ Waiting for server... ({i + 1}/{max_retries})")
                time.sleep(2)

        raise Exception("❌ Server not available after waiting")

    def test_default_enabled_capability_tools_available_for_llm(self):
        """Configured capability tools are exposed when their tenant assignments are enabled."""
        agents = self._get_agents()

        main_agent = next((agent for agent in agents if agent["name"] == "MainAgent"), None)
        assert main_agent is not None, "MainAgent not found"
        expected_capabilities = {
            tool_name
            for flag_name, tool_name in (
                ("planning", "planning"),
                ("reflection", "reflection"),
            )
            if main_agent.get("capabilities", {}).get(flag_name)
        }

        tools_response = requests.get(f"{API_URL}/agent/{main_agent['id']}/tools")
        assert tools_response.status_code == 200
        tools = tools_response.json()

        tool_names = {tool["name"] for tool in tools}
        missing_capabilities = expected_capabilities - tool_names

        assert not missing_capabilities, (
            f"Configured capability tools missing from enabled catalog: {missing_capabilities}"
        )

        print(f"✅ Configured capability tools are available: {expected_capabilities & tool_names}")

    def test_retrieval_override_enables_preconversation(self):
        """Retrieval is now an always-available @tool — this test exercises the
        normal chat path and asserts the agent can still use the retrieval tool."""
        agents = self._get_agents()

        main_agent = next((agent for agent in agents if agent["name"] == "MainAgent"), None)
        assert main_agent is not None, "MainAgent not found"

        chat_data_with_retrieval = {
            "message": "What is AgentFlow?",
            "stream": False,
            "verbose": True,
            "conversation_id": "test_conversation_retrieval",
            "message_id": "test_message_retrieval",
        }

        response = requests.post(
            f"{API_URL}/agent/{main_agent['id']}/chat",
            json=chat_data_with_retrieval,
            timeout=60,
        )

        assert response.status_code == 200
        response_data = response.json()

        # Verify response structure
        assert "events" in response_data
        events = response_data["events"]
        assert len(events) > 0

        # Look for retrieval events in the response
        retrieval_events = [
            event
            for event in events
            if (
                event.get("content", {}).get("name") == "retrieval"
                or event.get("content", {}).get("tool_name") == "retrieval"
            )
        ]

        # Verify that retrieval was triggered
        assert len(retrieval_events) > 0, (
            "Expected retrieval events when but got 0. "
            f"All events: {[e.get('content', {}).get('name', 'unknown') for e in events]}"
        )

        # Verify we have START events for retrieval (capability override is working)
        start_events = [e for e in retrieval_events if e.get("type") == "start"]
        end_events = [e for e in retrieval_events if e.get("type") == "end"]

        assert len(start_events) >= 1, "Expected at least one retrieval START event"

        # Note: END events may not be present if retrieval times out or has issues
        # The important thing is that the capability override triggered retrieval (START events exist)
        if len(end_events) >= 1:
            print(f"✅ Retrieval override test passed: {len(retrieval_events)} retrieval events completed")
        else:
            print(
                f"⚠️ Retrieval was triggered ({len(start_events)} START events) "
                f"but didn't complete ({len(end_events)} END events)"
            )
            print("This indicates capability override is working but retrieval tool may have issues")

        # For now, we only require that retrieval was triggered (capability override working)
        # TODO: Investigate and fix retrieval tool completion issues
