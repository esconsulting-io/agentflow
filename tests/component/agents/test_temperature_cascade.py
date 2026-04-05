"""
Test for temperature parameter cascading through agent execution.

This test verifies that temperature_override properly cascades from
the frontend request through to sub-agents and tool calls.
"""

import asyncio

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.core,
    pytest.mark.mock_only,
    pytest.mark.real_api,
    pytest.mark.slow,
    pytest.mark.streaming,
    pytest.mark.sub_agents,
]

from app.endpoints.shared import BaseAgentRequest
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.logging.enhanced_logger import get_logger
from framework.models.executable import Event
from framework.tools.tool import Tool
from framework.utils.kwargs_utils import build_call_id

logger = get_logger()


class TestTemperatureCascade:
    """Test temperature parameter cascade behavior."""

    def setup_method(self):
        """Set up test components."""

        # Create a simple tool that could theoretically use temperature
        def test_function(prompt: str) -> str:
            """Test function that could use temperature."""
            return f"Response to: {prompt}"

        self.test_tool = Tool(
            name="test_tool",
            description="Test tool that could use temperature",
            func=test_function,
        )

        # Create a sub-agent that would use temperature for LLM calls
        class TestSubAgent(SubAgent):
            def __init__(self):
                super().__init__(
                    name="TestSubAgent",
                    description="Test sub-agent for temperature testing",
                )
                # Sub-agents inherit LLM config from parent Agent class

        self.test_sub_agent = TestSubAgent()

        # Create master agent
        self.master_agent = Agent(
            name="TestMasterAgent",
            description="Master agent for testing temperature cascade",
        )
        self.master_agent.register_tool(self.test_tool)
        self.master_agent.register_sub_agent(self.test_sub_agent)

    def test_base_agent_request_temperature_default(self):
        """Test that BaseAgentRequest has correct temperature_override default."""
        print("\n🧪 Testing BaseAgentRequest temperature_override default...")

        # Create request with defaults
        request = BaseAgentRequest(message="Test message", conversation_id="test-conv", message_id="test-msg")

        # Should default to None
        assert request.temperature_override is None, (
            f"Expected temperature_override=None by default, got {request.temperature_override}"
        )

        # Test explicit setting
        request_with_temp = BaseAgentRequest(
            message="Test message",
            conversation_id="test-conv",
            message_id="test-msg",
            temperature_override=0.9,
        )

        assert request_with_temp.temperature_override == 0.9, (
            f"Expected temperature_override=0.9 when set, got {request_with_temp.temperature_override}"
        )

        print("✅ BaseAgentRequest temperature_override handling works correctly")

    @pytest.mark.asyncio
    async def test_temperature_passed_to_sub_agent_execute_as_tool(self):
        """Test that temperature is passed to sub-agent execute_as_tool method."""
        print("\n🧪 Testing temperature passed to sub-agent execute_as_tool...")

        # Test calling execute_as_tool directly with temperature
        temperature_received = None

        # Patch the sub-agent's run method to capture temperature_override
        original_run = self.test_sub_agent.run

        async def capture_temperature_run(*args, **kwargs):
            nonlocal temperature_received
            temperature_received = kwargs.get("temperature_override")
            # Return a simple event
            yield Event.end(call_id=build_call_id("test"), result="Test result")

        self.test_sub_agent.run = capture_temperature_run

        # Call execute_as_tool with temperature
        test_temperature = 0.3
        events = []
        async for event in self.test_sub_agent.execute_as_tool(message="Test message", temperature=test_temperature):
            events.append(event)

        # Restore original method
        self.test_sub_agent.run = original_run

        assert temperature_received == test_temperature, (
            f"Expected temperature {test_temperature} to be passed to sub-agent run, got {temperature_received}"
        )

        print(f"✅ Temperature {test_temperature} correctly passed to sub-agent")



if __name__ == "__main__":
    # Run the tests manually for debugging
    test_instance = TestTemperatureCascade()

    async def run_temperature_tests():
        test_instance.setup_method()

        test_instance.test_base_agent_request_temperature_default()
        await test_instance.test_temperature_passed_to_sub_agent_execute_as_tool()

        print("\n🎉 All temperature cascade tests completed!")

    asyncio.run(run_temperature_tests())
