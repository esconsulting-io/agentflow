"""
Test for nested tool event streaming from sub-agents.

This test verifies that when a main agent calls a sub-agent,
and that sub-agent calls its own tools, all the nested tool events
are properly streamed to the client for full observability.
"""

import pytest

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import Event, EventType, ExecutionContext
from framework.tools.tool import Tool
from framework.utils.kwargs_utils import build_call_id
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy
from tests.utils.agent_dispatch import execute_agent_sub_agent
from tests.utils.mock_services import MockLLMService

# Mark all tests in this module as core tests
pytestmark = [pytest.mark.core, pytest.mark.streaming]


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(
        monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4", "openai/gpt-5.4-mini"}), tenant_id="tenant-a"
    )


class TestNestedToolEventStreaming:
    """Test that nested tool events from sub-agents are properly streamed."""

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

        class MockMainAgent(Agent):
            def __init__(self):
                super().__init__(name="MockMainAgent", description="Test main agent", llm_service=mock_llm)

        main_agent = MockMainAgent()
        math_sub_agent = MathSubAgent()

        main_agent.register_sub_agent(math_sub_agent)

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
        context.persist_trace_phases = True

        # Sub-agent dispatch goes through ToolExecutor; the registered
        # sub-agent surface only exists so the LLM sees a tool schema.
        assert main_agent.tool_manager.get_tool("MathSubAgent") is not None, (
            "Sub-agent should be registered as a tool schema"
        )

        main_call_id = build_call_id("sub_agent_call")
        async for event in execute_agent_sub_agent(
            main_agent,
            agent_name="MathSubAgent",
            message="Please add 5 and 3 using the simple_math tool.",
            context=context,
            conversation_history=[],
            request_context=RuntimeContext(
                memory_enabled=True,
                context_snapshots={"MathSubAgent": {}},
                system_prompt_override="Use the available math tool to answer.",
            ),
        ):
            # Normalise call_id on the first START so downstream ordering checks
            # in the test use a stable reference. ToolExecutor builds the
            # sub-agent call id; we capture it from the first START event below.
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
        assert EventType.ERROR not in event_types, [event.content for event in events if event.type == EventType.ERROR]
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

        phase_names = {
            event.metadata.additional_data["phase_name"]
            for event in events
            if event.metadata and event.metadata.additional_data.get("trace_phase") is True
        }
        assert "execute_tool" in phase_names
        assert "prepare_tool_execution" in phase_names

        # Test 4: RESULT PASSTHROUGH - This tests the second bug we fixed
        # Before our fix: Sub-agent results wouldn't reach the main agent
        # After our fix: Results should be properly passed through

        # Check that we have actual meaningful content in DELTA events
        delta_events = [event for event in events if event.type == EventType.DELTA and event.content]
        assert len(delta_events) > 0, "Should have DELTA events with content"

        # Verify we get a meaningful result that indicates the tool was actually executed
        final_end_event = next(
            (event for event in reversed(events) if event.type == EventType.END and event.call_id == main_call_id),
            None,
        )

        assert final_end_event is not None, "Should have a final END event"

        # Check that the final result contains expected content (this would have failed before our fix)
        assert isinstance(final_end_event.content, dict)
        result = final_end_event.content.get("result")
        assert result, "Sub-agent END event must carry its result"
        result_str = str(result).lower()
        math_indicators = ["result", "8", "add", "calculation", "math"]
        assert any(indicator in result_str for indicator in math_indicators), (
            f"Final result should contain evidence of math calculation, got: {result}"
        )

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
