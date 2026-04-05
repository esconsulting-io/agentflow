"""
Test verbose flag propagation in agent execution.

Covers: verbose=True shows nested START events, verbose=False hides them,
and sub-agents inherit the verbose setting from their parent.
"""

from typing import Any

import pytest

pytestmark = [
    pytest.mark.core,
    pytest.mark.slow,
    pytest.mark.streaming,
    pytest.mark.sub_agents,
]

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.models.executable import Event
from framework.tools.tool import Tool


class TestVerboseFlagBehavior:
    """Test that verbose flag controls START event visibility."""

    def setup_method(self):
        def test_calculator(a: int, b: int, operation: str = "add") -> str:
            """Simple calculator tool."""
            if operation == "add":
                result = a + b
            elif operation == "multiply":
                result = a * b
            else:
                result = 0
            return f"Result: {result}"

        self.test_tool = Tool(
            name="test_calculator",
            description="Simple calculator",
            func=test_calculator,
        )

        class TestSubAgent(SubAgent):
            def __init__(self):
                super().__init__(
                    name="TestSubAgent",
                    description="Test sub-agent for verbose testing",
                )

                def format_result(value: int) -> str:
                    return f"Formatted: {value:,}"

                format_tool = Tool(
                    name="format_result",
                    description="Format numbers",
                    func=format_result,
                )
                self.register_tool(format_tool)

        self.test_sub_agent = TestSubAgent()

        self.master_agent = Agent(name="TestMasterAgent", description="Master agent for testing verbose fixes")
        self.master_agent.register_tool(self.test_tool)
        self.master_agent.register_sub_agent(self.test_sub_agent)

    async def _collect_events(self, event_generator) -> dict[str, list[Event]]:
        """Collect events organized by type."""
        events_by_type: dict[str, list[Event]] = {"start": [], "delta": [], "end": [], "error": []}

        async for event in event_generator:
            if isinstance(event, Event):
                event_type = event.type.value if hasattr(event.type, "value") else str(event.type)
                if event_type in events_by_type:
                    events_by_type[event_type].append(event)

        return events_by_type

    def _count_nested_starts(self, events_by_type: dict[str, list[Event]]) -> int:
        return len([e for e in events_by_type["start"] if e.parent_call_id is not None])

    @pytest.mark.asyncio
    async def test_verbose_true_shows_start_events(self):
        """verbose=True should emit START events including nested ones."""
        events = await self._collect_events(
            self.master_agent.run(
                input="Please use the test_calculator tool to add 5 and 3",
                stream=True,
                verbose=True,
                conversation_id="test-verbose-true",
                message_id="msg-1",
            )
        )

        assert len(events["start"]) > 0
        assert len(events["end"]) > 0

    @pytest.mark.asyncio
    async def test_verbose_false_hides_nested_start_events(self):
        """verbose=False should suppress nested START events but still emit root START and END."""
        events = await self._collect_events(
            self.master_agent.run(
                input="Please use the test_calculator tool to add 10 and 7",
                stream=True,
                verbose=False,
                conversation_id="test-verbose-false",
                message_id="msg-1",
            )
        )

        assert self._count_nested_starts(events) == 0
        total_terminal = len(events["end"]) + len(events["error"])
        assert total_terminal > 0

    @pytest.mark.asyncio
    async def test_sub_agent_verbose_inheritance(self):
        """Sub-agents should inherit verbose setting: True shows nested STARTs, False hides them."""
        events_true = await self._collect_events(
            self.master_agent.run(
                input="Please use TestSubAgent to format the number 1000",
                stream=True,
                verbose=True,
                conversation_id="test-sub-verbose-true",
                message_id="msg-1",
            )
        )

        events_false = await self._collect_events(
            self.master_agent.run(
                input="Please use TestSubAgent to format the number 2000",
                stream=True,
                verbose=False,
                conversation_id="test-sub-verbose-false",
                message_id="msg-2",
            )
        )

        assert self._count_nested_starts(events_true) > self._count_nested_starts(events_false)
        assert self._count_nested_starts(events_false) == 0
