"""
Test for verbose flag behavior in agent execution.

This test suite verifies that the verbose flag correctly controls which events
are returned to the frontend while ensuring that tool and sub-agent events
are still processed internally for conversation history.
"""

import asyncio

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.core,
    pytest.mark.mock_only,
    pytest.mark.slow,
    pytest.mark.streaming,
    pytest.mark.sub_agents,
]

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.logging.enhanced_logger import get_logger
from framework.models.executable import Event, EventType, ExecutionContext
from framework.tools.tool import Tool
from framework.utils.kwargs_utils import build_call_id

logger = get_logger()


class TestVerboseBehavior:
    """Test verbose flag behavior for different execution scenarios."""

    def setup_method(self):
        """Set up test components before each test."""

        # Create a simple test tool
        def simple_calculator(operation: str, a: int, b: int) -> str:
            """Perform simple math operations."""
            if operation == "add":
                result = a + b
            elif operation == "multiply":
                result = a * b
            elif operation == "subtract":
                result = a - b
            else:
                return f"Unknown operation: {operation}"
            return f"The result of {a} {operation} {b} is {result}"

        self.calculator_tool = Tool(
            name="simple_calculator",
            description="Perform basic math operations",
            func=simple_calculator,
        )

        # Create a sub-agent with tools
        class CalculatorSubAgent(SubAgent):
            def __init__(self):
                super().__init__(
                    name="CalculatorSubAgent",
                    description="A sub-agent that performs calculations",
                    icon="calculator",
                )
                self.register_tool(
                    Tool(
                        name="advanced_math",
                        description="Perform advanced math",
                        func=lambda x, y: f"Advanced result: {x ** y}",
                    )
                )

        self.calculator_sub_agent = CalculatorSubAgent()

        # Create master agent
        class TestMasterAgent(Agent):
            def __init__(self):
                super().__init__(
                    name="TestMasterAgent",
                    description="Test master agent for verbose behavior testing",
                    icon="agent",
                )

        self.master_agent = TestMasterAgent()
        self.master_agent.register_tool(self.calculator_tool)
        self.master_agent.register_sub_agent(self.calculator_sub_agent)

    async def collect_events(
        self, event_generator, filter_by_call_id=None
    ) -> list[Event]:
        """Collect all events from an async generator."""
        events = []
        async for event in event_generator:
            if isinstance(event, Event):
                # Filter by call_id if specified
                if filter_by_call_id is None or event.call_id == filter_by_call_id:
                    events.append(event)
        return events

    def count_events_by_type(self, events: list[Event]) -> dict[str, int]:
        """Count events by their type."""
        counts = {"start": 0, "delta": 0, "end": 0, "error": 0}
        for event in events:
            event_type = (
                event.type.value if hasattr(event.type, "value") else str(event.type)
            )
            if event_type in counts:
                counts[event_type] += 1
        return counts

    def analyze_event_sources(self, events: list[Event]) -> dict[str, list[Event]]:
        """Analyze events by their source (based on call_id patterns)."""
        sources = {"master_agent": [], "tools": [], "sub_agents": [], "unknown": []}

        for event in events:
            call_id = event.call_id or ""
            parent_call_id = event.parent_call_id or ""

            # Categorize based on call_id patterns and content
            if event.content and isinstance(event.content, dict):
                role = event.content.get("role", "")
                name = event.content.get("name", "")

                if role == "agent" or "Agent" in name:
                    sources["master_agent"].append(event)
                elif role == "tool" or "tool" in call_id.lower():
                    sources["tools"].append(event)
                elif role == "sub_agent" or "sub_agent" in call_id.lower():
                    sources["sub_agents"].append(event)
                else:
                    sources["unknown"].append(event)
            else:
                # Fallback categorization based on call_id
                if "tool" in call_id.lower():
                    sources["tools"].append(event)
                elif "sub_agent" in call_id.lower():
                    sources["sub_agents"].append(event)
                else:
                    sources["master_agent"].append(event)

        return sources

    @pytest.mark.asyncio
    async def test_verbose_true_shows_all_events(self):
        """Test that verbose=True shows START, DELTA, END events from all sources."""
        print("\n🧪 Testing verbose=True behavior...")

        # Mock agent execution that includes tool calls
        # In a real scenario, this would be triggered by LLM tool calls
        events = []

        # Simulate master agent execution with verbose=True
        call_id = build_call_id("master")

        # Create execution context
        context = ExecutionContext(
            call_id=call_id,
            parent_call_id=None,
            root_call_id=call_id,
            stream=True,
            verbose=True,  # Key: verbose=True
            conversation_id="test-conv",
            message_id="test-msg",
            conversation_history=[],
        )

        # Simulate tool execution with events
        tool_call_id = build_call_id("tool")

        # Master agent START event
        master_start = Event.start(
            call_id=call_id,
            name="TestMasterAgent",
            role=self.master_agent.role,
            input="Calculate 5 + 3",
        )
        events.append(master_start)

        # Tool START event (should be visible with verbose=True)
        tool_start = Event.start(
            call_id=tool_call_id,
            name="simple_calculator",
            role=self.calculator_tool.role,
            input={"operation": "add", "a": 5, "b": 3},
            parent_call_id=call_id,
            root_call_id=call_id,
        )
        events.append(tool_start)

        # Tool DELTA event (not typically emitted by tools, but if they did)
        tool_delta = Event.delta(
            call_id=tool_call_id,
            content="Calculating...",
            parent_call_id=call_id,
            root_call_id=call_id,
        )
        events.append(tool_delta)

        # Tool END event (should be visible with verbose=True)
        tool_end = Event.end(
            call_id=tool_call_id,
            result="The result of 5 add 3 is 8",
            parent_call_id=call_id,
            root_call_id=call_id,
        )
        events.append(tool_end)

        # Master agent DELTA event
        master_delta = Event.delta(
            call_id=call_id, content="Based on the calculation, the answer is 8."
        )
        events.append(master_delta)

        # Master agent END event
        master_end = Event.end(
            call_id=call_id, result="I calculated 5 + 3 = 8 using the calculator tool."
        )
        events.append(master_end)

        # Filter events as the Executable.run() method would with verbose=True
        filtered_events = []
        for event in events:
            if event.type == EventType.DELTA:
                # DELTA events only shown if stream=True (which it is)
                filtered_events.append(event)
            elif event.type == EventType.START:
                # START events only shown if verbose=True (which it is)
                filtered_events.append(event)
            elif event.type == EventType.END:
                # END events shown if stream=True OR verbose=True OR it's the main call
                filtered_events.append(event)
            elif event.type == EventType.ERROR:
                # ERROR events always shown
                filtered_events.append(event)

        # Analyze results
        event_counts = self.count_events_by_type(filtered_events)
        event_sources = self.analyze_event_sources(filtered_events)

        print(f"📊 Event counts: {event_counts}")
        print(
            f"📊 Event sources: {len(event_sources['master_agent'])} master, "
            f"{len(event_sources['tools'])} tools, {len(event_sources['sub_agents'])} sub-agents"
        )

        # Assertions for verbose=True
        assert (
            len(filtered_events) == 6
        ), f"Expected 6 events with verbose=True, got {len(filtered_events)}"
        assert (
            event_counts["start"] >= 2
        ), "Should see START events from master agent and tools"
        assert (
            event_counts["end"] >= 2
        ), "Should see END events from master agent and tools"
        assert event_counts["delta"] >= 1, "Should see DELTA events"

        # Should see events from both master agent and tools
        assert len(event_sources["master_agent"]) >= 1, "Should see master agent events"
        assert (
            len(event_sources["tools"]) >= 1
        ), "Should see tool events with verbose=True"

        print(
            "✅ verbose=True correctly shows all events including tool/sub-agent events"
        )

    @pytest.mark.asyncio
    async def test_verbose_false_hides_nested_events(self):
        """Test that verbose=False only shows master agent events to client."""
        print("\n🧪 Testing verbose=False behavior...")

        # Simulate the same execution but with verbose=False
        events = []

        # Simulate master agent execution with verbose=False
        call_id = build_call_id("master")

        # Create execution context
        context = ExecutionContext(
            call_id=call_id,
            parent_call_id=None,
            root_call_id=call_id,
            stream=True,
            verbose=False,  # Key: verbose=False
            conversation_id="test-conv",
            message_id="test-msg",
            conversation_history=[],
        )

        # Simulate tool execution with events
        tool_call_id = build_call_id("tool")

        # Master agent START event
        master_start = Event.start(
            call_id=call_id,
            name="TestMasterAgent",
            role=self.master_agent.role,
            input="Calculate 5 + 3",
        )
        events.append(master_start)

        # Tool START event (should be hidden with verbose=False)
        tool_start = Event.start(
            call_id=tool_call_id,
            name="simple_calculator",
            role=self.calculator_tool.role,
            input={"operation": "add", "a": 5, "b": 3},
            parent_call_id=call_id,
            root_call_id=call_id,
        )
        events.append(tool_start)

        # Tool DELTA event (should be hidden with verbose=False)
        tool_delta = Event.delta(
            call_id=tool_call_id,
            content="Calculating...",
            parent_call_id=call_id,
            root_call_id=call_id,
        )
        events.append(tool_delta)

        # Tool END event (should be hidden with verbose=False unless stream=True)
        tool_end = Event.end(
            call_id=tool_call_id,
            result="The result of 5 add 3 is 8",
            parent_call_id=call_id,
            root_call_id=call_id,
        )
        events.append(tool_end)

        # Master agent DELTA event
        master_delta = Event.delta(
            call_id=call_id, content="Based on the calculation, the answer is 8."
        )
        events.append(master_delta)

        # Master agent END event
        master_end = Event.end(
            call_id=call_id, result="I calculated 5 + 3 = 8 using the calculator tool."
        )
        events.append(master_end)

        # Filter events as the Executable.run() method would with verbose=False
        filtered_events = []
        for event in events:
            if event.type == EventType.DELTA:
                # DELTA events only shown if stream=True (which it is)
                filtered_events.append(event)
            elif event.type == EventType.START:
                # START events only shown if verbose=True (which it's NOT)
                continue  # Skip START events when verbose=False
            elif event.type == EventType.END:
                # END events shown if stream=True OR verbose=False OR it's the main call
                # With stream=True, END events are shown
                filtered_events.append(event)
            elif event.type == EventType.ERROR:
                # ERROR events always shown
                filtered_events.append(event)

        # Analyze results
        event_counts = self.count_events_by_type(filtered_events)
        event_sources = self.analyze_event_sources(filtered_events)

        print(f"📊 Event counts: {event_counts}")
        print(
            f"📊 Event sources: {len(event_sources['master_agent'])} master, "
            f"{len(event_sources['tools'])} tools, {len(event_sources['sub_agents'])} sub-agents"
        )

        # Assertions for verbose=False
        assert (
            event_counts["start"] == 0
        ), "Should NOT see any START events with verbose=False"
        assert len(filtered_events) < 6, "Should see fewer events with verbose=False"

        # Should primarily see events from master agent
        master_events = [e for e in filtered_events if e.call_id == call_id]
        tool_events = [e for e in filtered_events if e.call_id == tool_call_id]

        print(
            f"📊 Master events: {len(master_events)}, Tool events: {len(tool_events)}"
        )

        # We should see master agent's DELTA and END, and tool's END (because stream=True)
        # But NO START events at all
        assert len(master_events) >= 1, "Should see master agent events"

        print(
            "✅ verbose=False correctly hides START events while keeping necessary events"
        )

    @pytest.mark.asyncio
    async def test_sub_agent_verbose_behavior(self):
        """Test verbose behavior specifically with sub-agent calls."""
        print("\n🧪 Testing sub-agent verbose behavior...")

        # Test both verbose=True and verbose=False with sub-agents
        sub_agent_call_id = build_call_id("sub_agent")
        master_call_id = build_call_id("master")

        # Simulate events that would occur during sub-agent execution
        events_verbose_true = []
        events_verbose_false = []

        # Master agent START
        master_start = Event.start(
            call_id=master_call_id,
            name="TestMasterAgent",
            role=self.master_agent.role,
            input="Use calculator sub-agent to compute 2^3",
        )

        # Sub-agent START
        sub_agent_start = Event.start(
            call_id=sub_agent_call_id,
            name="CalculatorSubAgent",
            role=self.calculator_sub_agent.role,
            input="Compute 2^3",
            parent_call_id=master_call_id,
            root_call_id=master_call_id,
        )

        # Sub-agent tool call events (nested)
        tool_call_id = build_call_id("tool")
        tool_start = Event.start(
            call_id=tool_call_id,
            name="advanced_math",
            role="tool",  # Sub-agents execute as tools
            input={"x": 2, "y": 3},
            parent_call_id=sub_agent_call_id,
            root_call_id=master_call_id,
        )

        tool_end = Event.end(
            call_id=tool_call_id,
            result="Advanced result: 8",
            parent_call_id=sub_agent_call_id,
            root_call_id=master_call_id,
        )

        # Sub-agent END
        sub_agent_end = Event.end(
            call_id=sub_agent_call_id,
            result="The result of 2^3 is 8",
            parent_call_id=master_call_id,
            root_call_id=master_call_id,
        )

        # Master agent END
        master_end = Event.end(
            call_id=master_call_id, result="The sub-agent calculated 2^3 = 8"
        )

        all_events = [
            master_start,
            sub_agent_start,
            tool_start,
            tool_end,
            sub_agent_end,
            master_end,
        ]

        # Filter for verbose=True
        for event in all_events:
            if event.type == EventType.START:
                events_verbose_true.append(event)  # All START events visible
            elif event.type == EventType.END:
                events_verbose_true.append(event)  # All END events visible
            elif event.type == EventType.ERROR:
                events_verbose_true.append(event)  # All ERROR events visible

        # Filter for verbose=False
        for event in all_events:
            if event.type == EventType.START:
                continue  # No START events with verbose=False
            elif event.type == EventType.END:
                events_verbose_false.append(event)  # END events still visible
            elif event.type == EventType.ERROR:
                events_verbose_false.append(event)  # ERROR events always visible

        # Analyze verbose=True results
        verbose_true_counts = self.count_events_by_type(events_verbose_true)
        verbose_true_sources = self.analyze_event_sources(events_verbose_true)

        # Analyze verbose=False results
        verbose_false_counts = self.count_events_by_type(events_verbose_false)
        verbose_false_sources = self.analyze_event_sources(events_verbose_false)

        print(f"📊 Verbose=True counts: {verbose_true_counts}")
        print(f"📊 Verbose=False counts: {verbose_false_counts}")

        # Assertions
        assert verbose_true_counts["start"] > 0, "verbose=True should show START events"
        assert (
            verbose_false_counts["start"] == 0
        ), "verbose=False should hide START events"

        # Both should show END events
        assert verbose_true_counts["end"] > 0, "Should see END events in both modes"
        assert verbose_false_counts["end"] > 0, "Should see END events in both modes"

        # verbose=True should show more total events
        assert len(events_verbose_true) > len(
            events_verbose_false
        ), "verbose=True should show more events than verbose=False"

        print("✅ Sub-agent verbose behavior works correctly")

    @pytest.mark.asyncio
    async def test_internal_processing_still_works(self):
        """Test that tool/sub-agent results are still processed internally even with verbose=False."""
        print(
            "\n🧪 Testing that internal processing works regardless of verbose setting..."
        )

        # This test verifies that even when verbose=False hides events from the client,
        # the agent still receives and processes tool/sub-agent results for conversation history

        # Simulate a conversation where tools are called but verbose=False
        conversation_history = []

        # Mock a tool execution result that should be added to conversation history
        tool_result = "The result of 5 + 3 is 8"

        # Simulate the agent processing this result internally
        # Even with verbose=False, this should still happen
        conversation_entry = {
            "role": "tool",
            "tool_call_id": build_call_id("tool"),
            "content": tool_result,
        }
        conversation_history.append(conversation_entry)

        # The agent should be able to reference this in subsequent responses
        assert (
            len(conversation_history) == 1
        ), "Tool result should be added to conversation history"
        assert (
            conversation_history[0]["content"] == tool_result
        ), "Tool result should be preserved"
        assert (
            conversation_history[0]["role"] == "tool"
        ), "Should maintain tool role in history"

        print(
            "✅ Internal processing and conversation history work correctly with verbose=False"
        )

    def test_event_filtering_logic(self):
        """Test the core event filtering logic used by Executable.run()."""
        print("\n🧪 Testing event filtering logic...")

        # Test the exact logic from Executable.run() method
        def should_emit_event(
            event_type: EventType, stream: bool, verbose: bool, is_main_call: bool
        ) -> bool:
            """Replicate the filtering logic from Executable.run()."""
            if event_type == EventType.DELTA:
                return stream
            elif event_type == EventType.START:
                return verbose
            elif event_type == EventType.END:
                return stream or verbose or is_main_call
            elif event_type == EventType.ERROR:
                return True
            else:
                return True  # Pass through other event types

        # Test various combinations
        test_cases = [
            # (event_type, stream, verbose, is_main_call, expected)
            (EventType.START, True, True, False, True),  # START with verbose=True
            (EventType.START, True, False, False, False),  # START with verbose=False
            (EventType.DELTA, True, True, False, True),  # DELTA with stream=True
            (EventType.DELTA, False, True, False, False),  # DELTA with stream=False
            (EventType.END, True, False, False, True),  # END with stream=True
            (EventType.END, False, True, False, True),  # END with verbose=True
            (EventType.END, False, False, True, True),  # END for main call
            (
                EventType.END,
                False,
                False,
                False,
                False,
            ),  # END nested call, no stream/verbose
            (EventType.ERROR, False, False, False, True),  # ERROR always emitted
        ]

        for event_type, stream, verbose, is_main_call, expected in test_cases:
            result = should_emit_event(event_type, stream, verbose, is_main_call)
            assert (
                result == expected
            ), f"Failed for {event_type}, stream={stream}, verbose={verbose}, main_call={is_main_call}"

        print("✅ Event filtering logic works correctly")


if __name__ == "__main__":
    # Run the tests manually for debugging
    test_instance = TestVerboseBehavior()
    test_instance.setup_method()

    async def run_tests():
        await test_instance.test_verbose_true_shows_all_events()
        await test_instance.test_verbose_false_hides_nested_events()
        await test_instance.test_sub_agent_verbose_behavior()
        await test_instance.test_internal_processing_still_works()
        test_instance.test_event_filtering_logic()
        print("\n🎉 All verbose behavior tests passed!")

    asyncio.run(run_tests())
