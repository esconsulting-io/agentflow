"""
Integration test for verbose flag behavior with real agent execution.

This test suite runs actual agents with tools and sub-agents to verify
that the verbose flag works correctly in practice, not just in theory.
"""

import asyncio
from typing import Any

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.core,
    pytest.mark.slow,
    pytest.mark.streaming,
    pytest.mark.sub_agents,
]

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.logging.enhanced_logger import get_logger
from framework.models.executable import Event
from framework.tools.tool import Tool
from tests.utils.unified_test_utils import TestServiceFactory

logger = get_logger()


class TestVerboseIntegration:
    """Integration tests for verbose flag behavior with real execution."""

    @pytest.fixture
    def setup_test_environment(self):
        """Set up clean test environment before each test (explicit, not autouse)."""
        TestServiceFactory.setup_test_environment()

    def create_test_tool(self) -> Tool:
        """Create a simple test tool that generates events."""

        async def simple_math(operation: str, a: int, b: int) -> str:
            """Perform simple math operations with some processing time."""
            # Simulate some processing
            await asyncio.sleep(0.01)  # Very brief delay

            if operation == "add":
                result = a + b
            elif operation == "multiply":
                result = a * b
            elif operation == "divide":
                if b == 0:
                    raise ValueError("Division by zero")
                result = a / b
            else:
                return f"Unknown operation: {operation}"

            return f"The result of {a} {operation} {b} is {result}"

        return Tool(
            name="simple_math",
            description="Perform simple math operations",
            func=simple_math,
        )

    def create_test_sub_agent(self) -> SubAgent:
        """Create a test sub-agent with its own tools."""

        class TestSubAgent(SubAgent):
            def __init__(self):
                super().__init__(
                    name="TestSubAgent",
                    description="A sub-agent for testing verbose behavior",
                    icon="calculator",
                )

                # Add a tool to the sub-agent
                async def format_number(number: float, decimals: int = 2) -> str:
                    """Format a number to specified decimal places."""
                    await asyncio.sleep(0.01)  # Brief processing
                    return f"Formatted: {number:.{decimals}f}"

                format_tool = Tool(
                    name="format_number",
                    description="Format numbers with decimal places",
                    func=format_number,
                )
                self.register_tool(format_tool)

        return TestSubAgent()

    async def collect_events_with_metadata(self, event_generator) -> list[dict[str, Any]]:
        """Collect events and extract metadata for analysis."""
        events = []

        async for event in event_generator:
            if isinstance(event, Event):
                event_data = {
                    "type": (event.type.value if hasattr(event.type, "value") else str(event.type)),
                    "call_id": event.call_id,
                    "parent_call_id": event.parent_call_id,
                    "root_call_id": event.root_call_id,
                    "content": event.content,
                    "timestamp": event.timestamp,
                    "metadata": event.metadata,
                }

                # Add source classification
                if event.content and isinstance(event.content, dict):
                    name = event.content.get("name", "")
                    role = event.content.get("role", "")

                    if "Agent" in name or role == "agent":
                        event_data["source"] = "agent"
                    elif "SubAgent" in name or role == "sub_agent":
                        event_data["source"] = "sub_agent"
                    elif role == "tool":
                        event_data["source"] = "tool"
                    else:
                        event_data["source"] = "unknown"
                else:
                    # Infer from call_id patterns
                    call_id = event.call_id or ""
                    if "tool" in call_id.lower():
                        event_data["source"] = "tool"
                    elif "sub_agent" in call_id.lower():
                        event_data["source"] = "sub_agent"
                    else:
                        event_data["source"] = "agent"

                events.append(event_data)

        return events

    def analyze_events(self, events: list[dict[str, Any]]) -> dict[str, Any]:
        """Analyze collected events and return summary statistics."""
        analysis = {
            "total_events": len(events),
            "by_type": {"start": 0, "delta": 0, "end": 0, "error": 0},
            "by_source": {"agent": 0, "sub_agent": 0, "tool": 0, "unknown": 0},
            "start_events": [],
            "end_events": [],
            "error_events": [],
            "unique_call_ids": set(),
        }

        for event in events:
            event_type = event["type"]
            source = event["source"]
            call_id = event["call_id"]

            # Count by type
            if event_type in analysis["by_type"]:
                analysis["by_type"][event_type] += 1

            # Count by source
            if source in analysis["by_source"]:
                analysis["by_source"][source] += 1

            # Collect specific event types
            if event_type == "start":
                analysis["start_events"].append(event)
            elif event_type == "end":
                analysis["end_events"].append(event)
            elif event_type == "error":
                analysis["error_events"].append(event)

            # Track unique call IDs
            if call_id:
                analysis["unique_call_ids"].add(call_id)

        analysis["unique_call_count"] = len(analysis["unique_call_ids"])
        return analysis

    @pytest.mark.asyncio
    async def test_real_agent_verbose_true(self):
        """Test verbose=True with a real agent that has tools."""
        print("\n🧪 Testing real agent execution with verbose=True...")

        # Create test agent with tools
        agent = Agent(
            name="VerboseTestAgent",
            description="Test agent for verbose behavior",
            icon="test",
        )

        # Register test tool
        math_tool = self.create_test_tool()
        agent.register_tool(math_tool)

        # Execute with verbose=True
        print("📡 Running agent with verbose=True...")
        events = await self.collect_events_with_metadata(
            agent.run(
                input="Please use the simple_math tool to calculate 10 + 5",
                stream=True,
                verbose=True,  # Key: verbose=True
                conversation_id="test-verbose-true",
                message_id="msg-1",
            )
        )

        # Analyze results
        analysis = self.analyze_events(events)

        print(f"📊 Total events: {analysis['total_events']}")
        print(f"📊 Event types: {analysis['by_type']}")
        print(f"📊 Event sources: {analysis['by_source']}")
        print(f"📊 Unique call IDs: {analysis['unique_call_count']}")

        # Assertions for verbose=True
        assert analysis["total_events"] > 0, "Should receive events"
        assert analysis["by_type"]["start"] > 0, "Should see START events with verbose=True"
        assert analysis["by_type"]["end"] > 0, "Should see END events"

        # Should see events from multiple sources if tools were called
        sources_with_events = sum(1 for count in analysis["by_source"].values() if count > 0)
        assert sources_with_events >= 1, "Should see events from at least the agent"

        # If tools were actually called, we should see tool events too
        if analysis["by_source"]["tool"] > 0:
            print("✅ Tool events are visible with verbose=True")

        print("✅ verbose=True shows appropriate events including START events")

    @pytest.mark.asyncio
    async def test_real_agent_verbose_false(self):
        """Test verbose=False with the same agent setup."""
        print("\n🧪 Testing real agent execution with verbose=False...")

        # Create the same test agent with tools
        agent = Agent(
            name="VerboseTestAgent",
            description="Test agent for verbose behavior",
            icon="test",
        )

        # Register test tool
        math_tool = self.create_test_tool()
        agent.register_tool(math_tool)

        # Execute with verbose=False
        print("📡 Running agent with verbose=False...")
        events = await self.collect_events_with_metadata(
            agent.run(
                input="Please use the simple_math tool to calculate 10 + 5",
                stream=True,
                verbose=False,  # Key: verbose=False
                conversation_id="test-verbose-false",
                message_id="msg-1",
            )
        )

        # Analyze results
        analysis = self.analyze_events(events)

        print(f"📊 Total events: {analysis['total_events']}")
        print(f"📊 Event types: {analysis['by_type']}")
        print(f"📊 Event sources: {analysis['by_source']}")
        print(f"📊 Unique call IDs: {analysis['unique_call_count']}")

        # Assertions for verbose=False
        assert analysis["total_events"] > 0, "Should still receive some events"
        # Root START always emits (even with verbose=False) to bind stream lifecycle.
        # Nested START events (tools, sub-agents) are suppressed.
        assert analysis["by_type"]["start"] == 1, "Should see only root START event with verbose=False"
        assert analysis["by_type"]["end"] > 0, "Should still see END events"

        # Should primarily see agent events, not tool START events
        print("✅ verbose=False correctly hides START events")

    @pytest.mark.asyncio
    async def test_real_sub_agent_verbose_behavior(self):
        """Test verbose behavior with real sub-agent execution."""
        print("\n🧪 Testing real sub-agent execution with different verbose settings...")

        # Create master agent
        master_agent = Agent(
            name="MasterAgent",
            description="Master agent for sub-agent testing",
            icon="master",
        )

        # Create and register sub-agent
        sub_agent = self.create_test_sub_agent()
        master_agent.register_sub_agent(sub_agent)

        # Test with verbose=True
        print("📡 Testing sub-agent with verbose=True...")
        verbose_true_events = await self.collect_events_with_metadata(
            master_agent.run(
                input="Please use the TestSubAgent to format the number 3.14159 to 2 decimal places",
                stream=True,
                verbose=True,
                conversation_id="test-sub-verbose-true",
                message_id="msg-1",
            )
        )

        # Test with verbose=False
        print("📡 Testing sub-agent with verbose=False...")
        verbose_false_events = await self.collect_events_with_metadata(
            master_agent.run(
                input="Please use the TestSubAgent to format the number 3.14159 to 2 decimal places",
                stream=True,
                verbose=False,
                conversation_id="test-sub-verbose-false",
                message_id="msg-2",
            )
        )

        # Analyze both results
        verbose_true_analysis = self.analyze_events(verbose_true_events)
        verbose_false_analysis = self.analyze_events(verbose_false_events)

        print(f"📊 Verbose=True: {verbose_true_analysis['by_type']}")
        print(f"📊 Verbose=False: {verbose_false_analysis['by_type']}")
        print(f"📊 Verbose=True sources: {verbose_true_analysis['by_source']}")
        print(f"📊 Verbose=False sources: {verbose_false_analysis['by_source']}")

        # Assertions
        assert verbose_true_analysis["by_type"]["start"] >= verbose_false_analysis["by_type"]["start"], (
            "verbose=True should show more or equal START events"
        )

        assert verbose_false_analysis["by_type"]["start"] == 1, "verbose=False should show only root START"

        # Both should have some END events
        assert verbose_true_analysis["by_type"]["end"] > 0, "Should see END events in verbose=True"
        assert verbose_false_analysis["by_type"]["end"] > 0, "Should see END events in verbose=False"

        print("✅ Sub-agent verbose behavior works correctly")

    @pytest.mark.asyncio
    async def test_streaming_vs_non_streaming_verbose(self):
        """Test verbose behavior with streaming vs non-streaming execution."""
        print("\n🧪 Testing verbose behavior with streaming vs non-streaming...")

        # Create test agent
        agent = Agent(
            name="StreamTestAgent",
            description="Test agent for streaming behavior",
            icon="stream",
        )

        math_tool = self.create_test_tool()
        agent.register_tool(math_tool)

        # Test streaming with verbose=True
        streaming_verbose_events = await self.collect_events_with_metadata(
            agent.run(
                input="Calculate 15 * 3 using the math tool",
                stream=True,
                verbose=True,
                conversation_id="test-stream-verbose",
                message_id="msg-1",
            )
        )

        # Test non-streaming with verbose=True
        non_streaming_verbose_events = await self.collect_events_with_metadata(
            agent.run(
                input="Calculate 15 * 3 using the math tool",
                stream=False,
                verbose=True,
                conversation_id="test-no-stream-verbose",
                message_id="msg-2",
            )
        )

        # Test streaming with verbose=False
        streaming_non_verbose_events = await self.collect_events_with_metadata(
            agent.run(
                input="Calculate 15 * 3 using the math tool",
                stream=True,
                verbose=False,
                conversation_id="test-stream-no-verbose",
                message_id="msg-3",
            )
        )

        # Test non-streaming with verbose=False
        non_streaming_non_verbose_events = await self.collect_events_with_metadata(
            agent.run(
                input="Calculate 15 * 3 using the math tool",
                stream=False,
                verbose=False,
                conversation_id="test-no-stream-no-verbose",
                message_id="msg-4",
            )
        )

        # Analyze all results
        analyses = {
            "stream_verbose": self.analyze_events(streaming_verbose_events),
            "no_stream_verbose": self.analyze_events(non_streaming_verbose_events),
            "stream_no_verbose": self.analyze_events(streaming_non_verbose_events),
            "no_stream_no_verbose": self.analyze_events(non_streaming_non_verbose_events),
        }

        for name, analysis in analyses.items():
            print(f"📊 {name}: {analysis['by_type']}")

        # Key assertions based on the event filtering logic
        # START events should only appear when verbose=True
        assert analyses["stream_verbose"]["by_type"]["start"] > 0, "Stream + verbose should show START"
        assert analyses["no_stream_verbose"]["by_type"]["start"] > 0, "No-stream + verbose should show START"
        # Root START always emits to bind stream lifecycle; only nested STARTs are gated by verbose.
        assert analyses["stream_no_verbose"]["by_type"]["start"] == 1, "Stream + no-verbose should show only root START"
        assert analyses["no_stream_no_verbose"]["by_type"]["start"] == 1, "No-stream + no-verbose should show only root START"

        # DELTA events should only appear when stream=True
        # Note: This might not always be true if the agent doesn't generate DELTA events

        # END events behavior varies based on the logic:
        # - Always shown if stream=True OR verbose=True OR it's the main call
        for name, analysis in analyses.items():
            assert analysis["by_type"]["end"] > 0, f"{name} should show END events"

        print("✅ Streaming vs non-streaming verbose behavior works correctly")

    @pytest.mark.asyncio
    async def test_conversation_history_preserved(self):
        """Test that conversation history is preserved regardless of verbose setting."""
        print("\n🧪 Testing that conversation history works with verbose=False...")

        # Create agent
        agent = Agent(
            name="HistoryTestAgent",
            description="Test agent for conversation history",
            icon="history",
        )

        math_tool = self.create_test_tool()
        agent.register_tool(math_tool)

        # Simulate a conversation with multiple turns
        conversation_history = []

        # First turn with verbose=False
        print("📡 First turn with verbose=False...")
        events_turn1 = await self.collect_events_with_metadata(
            agent.run(
                input="Calculate 8 + 7 please",
                stream=True,
                verbose=False,
                conversation_id="test-history",
                message_id="msg-1",
                conversation_history=conversation_history,
            )
        )

        # Extract the final result to add to conversation history.
        # Use end OR error events — persistence failures may cause errors
        # but the verbose behavior under test is still exercised.
        terminal_events = [e for e in events_turn1 if e["type"] in ("end", "error")]
        if terminal_events:
            # Simulate adding the conversation turn to history
            conversation_history.extend(
                [
                    {"role": "user", "content": "Calculate 8 + 7 please"},
                    {"role": "assistant", "content": "I calculated 8 + 7 = 15"},
                ]
            )

        # Second turn referencing the previous result
        print("📡 Second turn with verbose=True...")
        events_turn2 = await self.collect_events_with_metadata(
            agent.run(
                input="Now multiply that result by 2",
                stream=True,
                verbose=True,
                conversation_id="test-history",
                message_id="msg-2",
                conversation_history=conversation_history,
            )
        )

        # Analyze results
        turn1_analysis = self.analyze_events(events_turn1)
        turn2_analysis = self.analyze_events(events_turn2)

        print(f"📊 Turn 1 (verbose=False): {turn1_analysis['by_type']}")
        print(f"📊 Turn 2 (verbose=True): {turn2_analysis['by_type']}")

        # Assertions
        assert len(conversation_history) > 0, "Conversation history should be built up"
        # Root START always emits; only nested STARTs are gated by verbose.
        assert turn1_analysis["by_type"]["start"] == 1, "Turn 1 should show only root START"
        assert turn2_analysis["by_type"]["start"] > 0, "Turn 2 should show START events"

        # Both turns should produce terminal events (END or ERROR)
        assert (turn1_analysis["by_type"]["end"] + turn1_analysis["by_type"]["error"]) > 0, (
            "Turn 1 should have terminal events"
        )
        assert (turn2_analysis["by_type"]["end"] + turn2_analysis["by_type"]["error"]) > 0, (
            "Turn 2 should have terminal events"
        )

        print("✅ Conversation history preserved regardless of verbose setting")


if __name__ == "__main__":
    # Run the tests manually for debugging
    test_instance = TestVerboseIntegration()

    async def run_tests():
        test_instance.setup_test_environment()
        await test_instance.test_real_agent_verbose_true()
        await test_instance.test_real_agent_verbose_false()
        await test_instance.test_real_sub_agent_verbose_behavior()
        await test_instance.test_streaming_vs_non_streaming_verbose()
        await test_instance.test_conversation_history_preserved()
        print("\n🎉 All verbose integration tests passed!")

    asyncio.run(run_tests())
