"""Verify temperature propagation through the sub-agent tool boundary."""

import pytest

from framework.agents.sub_agent import SubAgent
from framework.models.executable import Event
from framework.utils.kwargs_utils import build_call_id

# Mark all tests in this module
pytestmark = [
    pytest.mark.core,
    pytest.mark.mock_only,
    pytest.mark.streaming,
    pytest.mark.sub_agents,
]


class TestTemperatureCascade:
    """Test temperature parameter cascade behavior."""

    def setup_method(self):
        """Set up test components."""

        class TestSubAgent(SubAgent):
            def __init__(self):
                super().__init__(
                    name="TestSubAgent",
                    description="Test sub-agent for temperature testing",
                )
                # Sub-agents inherit LLM config from parent Agent class

        self.test_sub_agent = TestSubAgent()

    @pytest.mark.asyncio
    async def test_temperature_passed_to_sub_agent_execute_as_tool(self):
        """Test that temperature is passed to sub-agent execute_as_tool method."""
        temperature_received = None

        async def capture_temperature_run(*_args, **kwargs):
            nonlocal temperature_received
            temperature_received = kwargs.get("temperature")
            yield Event.end(call_id=build_call_id("test"), result="Test result")

        self.test_sub_agent.run = capture_temperature_run

        test_temperature = 0.3
        events = []
        async for event in self.test_sub_agent.execute_as_tool(message="Test message", temperature=test_temperature):
            events.append(event)

        assert temperature_received == test_temperature, (
            f"Expected temperature {test_temperature} to be passed to sub-agent run, got {temperature_received}"
        )
