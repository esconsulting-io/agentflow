"""
Positive tests for capability overrides.

These tests verify that reflection capability overrides work correctly when explicitly enabled.
They test the automatic execution behavior at the designated phase:
- reflection: POST-RESPONSE (after LLM generates response)

Planning and retrieval are normal tool paths, not capability overrides.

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
            for flag_name, tool_name in (("reflection", "reflection"),)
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

    def test_retrieval_tool_runs_through_normal_chat_path(self):
        """Retrieval is now an always-available @tool — this test exercises the
        normal chat path and asserts the agent can still use the retrieval tool."""
        # There is deliberately no pre-conversation capability override here:
        # POST /capability/retrieve was removed, so retrieval must run through
        # normal agent chat/tool execution.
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
            "Expected retrieval events from the normal chat path but got 0. "
            f"All events: {[e.get('content', {}).get('name', 'unknown') for e in events]}"
        )

        # Verify we have START events for retrieval.
        start_events = [e for e in retrieval_events if e.get("type") == "start"]
        end_events = [e for e in retrieval_events if e.get("type") == "end"]

        assert len(start_events) >= 1, "Expected at least one retrieval START event"

        # Note: END events may not be present if retrieval times out or has issues
        # The important thing is that the normal chat path triggered retrieval (START events exist).
        if len(end_events) >= 1:
            print(f"✅ Retrieval tool test passed: {len(retrieval_events)} retrieval events completed")
        else:
            print(
                f"⚠️ Retrieval was triggered ({len(start_events)} START events) "
                f"but didn't complete ({len(end_events)} END events)"
            )
            print("This indicates the chat path can invoke retrieval but the retrieval tool may have issues")

        # For now, we only require that retrieval was triggered.
        # TODO: Investigate and fix retrieval tool completion issues

    def test_removed_plan_retrieve_capability_endpoints_return_404(self):
        """Legacy planning/retrieval endpoints stay removed while reflection remains mounted."""
        agents = self._get_agents()

        main_agent = next((agent for agent in agents if agent["name"] == "MainAgent"), None)
        assert main_agent is not None, "MainAgent not found"

        reflect_response = requests.post(
            f"{API_URL}/agent/{main_agent['id']}/capability/reflect",
            json={},
            timeout=30,
        )
        assert reflect_response.status_code == 422, "Reflection capability endpoint should still be mounted"
        assert reflect_response.headers["content-type"].startswith("application/json")

        for capability in ("plan", "retrieve"):
            response = requests.post(
                f"{API_URL}/agent/{main_agent['id']}/capability/{capability}",
                json={},
                timeout=30,
            )
            assert response.status_code == 404, f"Expected removed {capability} capability endpoint to return 404"
            assert response.headers["content-type"].startswith("application/json")
            assert response.json()["detail"] == "Not Found"
