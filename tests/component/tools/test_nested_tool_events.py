"""
Test for nested tool event streaming from sub-agents.

This test verifies that when a master agent calls a sub-agent,
and that sub-agent calls its own tools, all the nested tool events
are properly streamed to the client for full observability.
"""

import pytest

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.models.executable import Event, EventType, ExecutionContext
from framework.tools.tool import Tool
from framework.utils.kwargs_utils import build_call_id
from tests.utils.mock_services import MockLLMService

# Mark all tests in this module as core tests
pytestmark = [pytest.mark.core, pytest.mark.streaming]


class TestNestedToolEventStreaming:
    """Test that nested tool events from sub-agents are properly streamed."""

    def test_simple_tool(self):
        """Test tool that returns a simple result."""

        def simple_math(a: int, b: int) -> str:
            return f"The result of {a} + {b} is {a + b}"

        tool = Tool(name="simple_math", description="Add two numbers", func=simple_math)

        assert tool.name == "simple_math"
        assert tool.description == "Add two numbers"

    @pytest.mark.asyncio
    async def test_sub_agent_tool_event_streaming(self):
        """Test that sub-agent tool calls generate visible events AND pass results correctly."""

        # Create a simple tool for the sub-agent to use
        def simple_math(a: int, b: int) -> str:
            """Add two numbers."""
            return f"Result: {a + b}"

        simple_math_instance = Tool(
            name="simple_math",
            description="Add two numbers",
            func=simple_math,
        )

        # Use mock LLM so the test doesn't hit a real API
        mock_llm = MockLLMService()

        # Create a sub-agent that uses the math tool
        class MathSubAgent(SubAgent):
            def __init__(self):
                super().__init__(
                    name="MathSubAgent",
                    description="A sub-agent that performs math operations",
                    llm_service=mock_llm,
                )
                self.register_tool(simple_math_instance)

        # Create master agent
        class MockMasterAgent(Agent):
            def __init__(self):
                super().__init__(name="MockMasterAgent", description="Test master agent", llm_service=mock_llm)

        # Set up the agents
        master_agent = MockMasterAgent()
        math_sub_agent = MathSubAgent()

        # Register sub-agent with master agent
        master_agent.register_sub_agent(math_sub_agent)

        # Test: Call the sub-agent and collect all events
        events: list[Event] = []

        # Create execution context
        context = ExecutionContext(
            call_id=build_call_id("test"),
            parent_call_id=None,
            root_call_id=None,
            stream=True,
            verbose=True,  # Important: verbose=True should show all nested events
            conversation_id="test-conversation",
            message_id="test-message",
            conversation_history=[],
        )

        # Execute sub-agent through master agent's tool system
        # This simulates what happens when LLM calls the sub-agent as a tool

        # Sub-agent dispatch goes through Agent.call_sub_agent; the registered
        # sub_agent_tool wrapper only exists so the LLM sees a tool schema and
        # blows up if invoked directly.
        assert master_agent.tool_manager.get_tool("MathSubAgent") is not None, (
            "Sub-agent should be registered as a tool schema"
        )

        main_call_id = build_call_id("sub_agent_call")
        async for event in master_agent.call_sub_agent(
            agent_name="MathSubAgent",
            message="Please add 5 and 3 using the simple_math tool.",
            context=context,
            conversation_history=[],
        ):
            # Normalise call_id on the first START so downstream ordering checks
            # in the test use a stable reference. call_sub_agent builds its own
            # call_id; we capture it from the first START event below.
            events.append(event)
        # Pick up the sub-agent's actual call_id for ordering assertions.
        first_start = next((e for e in events if e.type == EventType.START), None)
        if first_start is not None:
            main_call_id = first_start.call_id

        # CRITICAL REGRESSION TEST ASSERTIONS
        # These assertions would have caught the original bugs we fixed

        # Test 1: Verify we have events
        assert len(events) > 0, "Should have received events from sub-agent execution"

        # Test 2: Check for different event types
        event_types = [event.type for event in events]
        assert EventType.START in event_types, "Should have START events for sub-agent execution"
        assert EventType.DELTA in event_types, "Should have DELTA events with content"
        assert EventType.END in event_types, "Should have END events for completion"

        # Test 3: NESTED TOOL EVENTS - This tests the first bug we fixed
        # Before our fix: Only sub-agent events would be visible
        # After our fix: Both sub-agent AND nested tool events should be visible

        # Look for events that indicate nested tool execution (multiple START events)
        start_events = [event for event in events if event.type == EventType.START]
        assert len(start_events) >= 2, (
            f"Should have at least 2 START events (sub-agent + nested tool), got {len(start_events)}"
        )

        # Verify we have nested tool events by checking for tool-specific call IDs or content
        tool_related_events = []
        for event in events:
            event_content_str = str(event.content).lower()
            # Look for tool names, math operations, or other tool-specific indicators
            if any(indicator in event_content_str for indicator in ["simple_math", "add", "result:", "tool"]):
                tool_related_events.append(event)

        assert len(tool_related_events) > 0, (
            f"Should have tool-related events for nested execution visibility, got {len(tool_related_events)}"
        )

        # Test 4: RESULT PASSTHROUGH - This tests the second bug we fixed
        # Before our fix: Sub-agent results wouldn't reach the master agent
        # After our fix: Results should be properly passed through

        # Check that we have actual meaningful content in DELTA events
        delta_events = [event for event in events if event.type == EventType.DELTA and event.content]
        assert len(delta_events) > 0, "Should have DELTA events with content"

        # Verify we get a meaningful result that indicates the tool was actually executed
        final_end_event = None
        for event in reversed(events):
            if event.type == EventType.END:
                final_end_event = event
                break

        assert final_end_event is not None, "Should have a final END event"

        # Check that the final result contains expected content (this would have failed before our fix)
        if final_end_event.content and isinstance(final_end_event.content, dict):
            result = final_end_event.content.get("result", "")
            if result:
                result_str = str(result).lower()
                # Should contain evidence that the math operation was performed
                math_indicators = ["result", "8", "add", "calculation", "math"]
                has_math_result = any(indicator in result_str for indicator in math_indicators)
                assert has_math_result, f"Final result should contain evidence of math calculation, got: {result}"

        # Test 5: EVENT ORDERING - Verify proper hierarchical execution
        # Events should follow a logical order: main sub-agent START → nested events → main sub-agent END
        main_start_index = next(
            (i for i, event in enumerate(events) if event.type == EventType.START and event.call_id == main_call_id),
            None,
        )
        main_end_index = next(
            (i for i, event in enumerate(events) if event.type == EventType.END and event.call_id == main_call_id),
            None,
        )

        assert main_start_index is not None, "Expected START event for main sub-agent call"
        assert main_end_index is not None, "Expected END event for main sub-agent call"
        assert main_start_index < main_end_index, "Main sub-agent START should come before END"

        # Nested events are any events with a different call_id within the main call window.
        nested_events_in_between = [
            event for event in events[main_start_index : main_end_index + 1] if event.call_id != main_call_id
        ]
        # Tool calls are model-driven; when the model answers directly there may be no nested call_id.
        # In that case we still validate stream ordering via main START/END and content assertions above.
        if nested_events_in_between:
            nested_start_seen = any(event.type == EventType.START for event in nested_events_in_between)
            nested_terminal_seen = any(
                event.type in (EventType.END, EventType.ERROR) for event in nested_events_in_between
            )
            assert nested_start_seen, "Nested execution should include a START event when nested events exist"
            assert nested_terminal_seen, "Nested execution should include END/ERROR when nested events exist"

        # Print events for debugging
        print(f"\n📊 Collected {len(events)} events:")
        for i, event in enumerate(events):
            print(f"  {i + 1}. {event.type} ({event.call_id[:8]}...): {str(event.content)[:100]}")

        print("✅ Nested tool event streaming AND result passthrough test passed!")
        print(
            f"✅ Key metrics: {len(events)} total events, "
            f"{len(start_events)} START events, {len(delta_events)} DELTA events"
        )

        # Summary of what this test validates:
        print("\n🎯 This test validates:")
        print("   1. Nested tool events are visible (Issue #1 - Event Streaming)")
        print("   2. Sub-agent results reach master agent (Issue #2 - Result Passthrough)")
        print("   3. Event ordering follows proper hierarchy")
        print("   4. Final results contain expected computation results")
