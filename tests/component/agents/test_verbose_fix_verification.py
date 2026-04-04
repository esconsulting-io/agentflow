"""
Test to verify that the verbose flag fixes are working correctly.

This test verifies that the bug fixes for verbose flag propagation
are working correctly in the API endpoints and agent execution.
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

from app.endpoints.shared import BaseAgentRequest
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.logging.enhanced_logger import get_logger
from framework.models.executable import Event
from framework.tools.tool import Tool

logger = get_logger()


class TestVerboseFixVerification:
    """Test that verbose flag fixes work correctly."""

    def setup_method(self):
        """Set up test components."""

        # Create a simple tool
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

        # Create a sub-agent
        class TestSubAgent(SubAgent):
            def __init__(self):
                super().__init__(
                    name="TestSubAgent",
                    description="Test sub-agent for verbose testing",
                )

                # Add a tool to the sub-agent
                def format_result(value: int) -> str:
                    return f"Formatted: {value:,}"

                format_tool = Tool(
                    name="format_result",
                    description="Format numbers",
                    func=format_result,
                )
                self.register_tool(format_tool)

        self.test_sub_agent = TestSubAgent()

        # Create master agent
        self.master_agent = Agent(name="TestMasterAgent", description="Master agent for testing verbose fixes")
        self.master_agent.register_tool(self.test_tool)
        self.master_agent.register_sub_agent(self.test_sub_agent)

    async def collect_events_by_type(self, event_generator) -> dict[str, list[Event]]:
        """Collect events organized by type."""
        events_by_type = {"start": [], "delta": [], "end": [], "error": []}

        async for event in event_generator:
            if isinstance(event, Event):
                event_type = event.type.value if hasattr(event.type, "value") else str(event.type)
                if event_type in events_by_type:
                    events_by_type[event_type].append(event)

        return events_by_type

    def analyze_event_sources(self, events_by_type: dict[str, list[Event]]) -> dict[str, Any]:
        """Analyze the sources of events."""
        analysis = {
            "total_start_events": len(events_by_type["start"]),
            "nested_start_events": len([e for e in events_by_type["start"] if e.parent_call_id is not None]),
            "total_end_events": len(events_by_type["end"]),
            "total_delta_events": len(events_by_type["delta"]),
            "start_sources": [],
            "end_sources": [],
        }

        # Analyze START events
        for event in events_by_type["start"]:
            if event.content and isinstance(event.content, dict):
                name = event.content.get("name", "unknown")
                role = event.content.get("role", "unknown")
                analysis["start_sources"].append(f"{name} ({role})")

        # Analyze END events
        for event in events_by_type["end"]:
            call_id = event.call_id or "unknown"
            if "tool" in call_id.lower():
                analysis["end_sources"].append("tool")
            elif "sub_agent" in call_id.lower():
                analysis["end_sources"].append("sub_agent")
            else:
                analysis["end_sources"].append("agent")

        return analysis

    @pytest.mark.asyncio
    async def test_verbose_true_shows_start_events(self):
        """Test that verbose=True shows START events from all components."""
        print("\n🧪 Testing verbose=True shows START events...")

        # Run agent with verbose=True
        events_by_type = await self.collect_events_by_type(
            self.master_agent.run(
                input="Please use the test_calculator tool to add 5 and 3",
                stream=True,
                verbose=True,  # Should show START events
                conversation_id="test-verbose-true",
                message_id="msg-1",
            )
        )

        analysis = self.analyze_event_sources(events_by_type)

        print(f"📊 START events found: {analysis['total_start_events']}")
        print(f"📊 Nested START events found: {analysis['nested_start_events']}")
        print(f"📊 START sources: {analysis['start_sources']}")
        print(f"📊 END events found: {analysis['total_end_events']}")

        # With verbose=True, we should see START events
        assert analysis["total_start_events"] > 0, (
            f"Expected START events with verbose=True, but got {analysis['total_start_events']}"
        )

        # Should see END events too
        assert analysis["total_end_events"] > 0, f"Expected END events, but got {analysis['total_end_events']}"

        print("✅ verbose=True correctly shows START events")

    @pytest.mark.asyncio
    async def test_verbose_false_hides_start_events(self):
        """Test that verbose=False hides START events."""
        print("\n🧪 Testing verbose=False hides START events...")

        # Run agent with verbose=False
        events_by_type = await self.collect_events_by_type(
            self.master_agent.run(
                input="Please use the test_calculator tool to add 10 and 7",
                stream=True,
                verbose=False,  # Should hide START events
                conversation_id="test-verbose-false",
                message_id="msg-1",
            )
        )

        analysis = self.analyze_event_sources(events_by_type)

        print(f"📊 START events found: {analysis['total_start_events']}")
        print(f"📊 START sources: {analysis['start_sources']}")
        print(f"📊 END events found: {analysis['total_end_events']}")

        # With verbose=False, we should NOT see nested START events (tools/sub-agents),
        # but root-level agent START still emits to bind the stream lifecycle to a call_id.
        assert analysis["nested_start_events"] == 0, (
            f"Expected no nested START events with verbose=False, but got {analysis['nested_start_events']}"
        )

        # Should still see terminal events (END or ERROR) for results
        total_terminal = analysis["total_end_events"] + len(events_by_type["error"])
        assert total_terminal > 0, (
            f"Expected terminal events even with verbose=False, but got end={analysis['total_end_events']} error={len(events_by_type['error'])}"
        )

        print("✅ verbose=False correctly hides START events")

    @pytest.mark.asyncio
    async def test_sub_agent_verbose_inheritance(self):
        """Test that sub-agents inherit verbose setting from parent."""
        print("\n🧪 Testing sub-agent verbose inheritance...")

        # Test with verbose=True
        events_verbose_true = await self.collect_events_by_type(
            self.master_agent.run(
                input="Please use TestSubAgent to format the number 1000",
                stream=True,
                verbose=True,
                conversation_id="test-sub-verbose-true",
                message_id="msg-1",
            )
        )

        # Test with verbose=False
        events_verbose_false = await self.collect_events_by_type(
            self.master_agent.run(
                input="Please use TestSubAgent to format the number 2000",
                stream=True,
                verbose=False,
                conversation_id="test-sub-verbose-false",
                message_id="msg-2",
            )
        )

        analysis_true = self.analyze_event_sources(events_verbose_true)
        analysis_false = self.analyze_event_sources(events_verbose_false)

        print(f"📊 Verbose=True START events: {analysis_true['total_start_events']}")
        print(f"📊 Verbose=False START events: {analysis_false['total_start_events']}")
        print(f"📊 Verbose=True nested START events: {analysis_true['nested_start_events']}")
        print(f"📊 Verbose=False nested START events: {analysis_false['nested_start_events']}")

        # verbose=True should show START events, verbose=False should not
        assert analysis_true["nested_start_events"] > analysis_false["nested_start_events"], (
            "verbose=True should show more START events than verbose=False"
        )

        assert analysis_false["nested_start_events"] == 0, (
            f"verbose=False should show no nested START events, got {analysis_false['nested_start_events']}"
        )

        print("✅ Sub-agent verbose inheritance works correctly")

    def test_base_agent_request_verbose_default(self):
        """Test that BaseAgentRequest has correct verbose default."""
        print("\n🧪 Testing BaseAgentRequest verbose default...")

        # Create request with defaults
        request = BaseAgentRequest(message="Test message", conversation_id="test-conv", message_id="test-msg")

        # Should default to False
        assert request.verbose is False, f"Expected verbose=False by default, got {request.verbose}"

        # Test explicit setting
        request_verbose = BaseAgentRequest(
            message="Test message",
            conversation_id="test-conv",
            message_id="test-msg",
            verbose=True,
        )

        assert request_verbose.verbose is True, f"Expected verbose=True when set, got {request_verbose.verbose}"

        print("✅ BaseAgentRequest verbose handling works correctly")

    @pytest.mark.asyncio
    async def test_direct_sub_agent_execution_verbose(self):
        """Test verbose flag in direct sub-agent execution."""
        print("\n🧪 Testing direct sub-agent execution verbose handling...")

        # Test sub-agent directly with verbose=True
        events_verbose_true = await self.collect_events_by_type(
            self.test_sub_agent.run(
                input="Format the number 12345",
                stream=True,
                verbose=True,
                conversation_id="test-direct-true",
                message_id="msg-1",
            )
        )

        # Test sub-agent directly with verbose=False
        events_verbose_false = await self.collect_events_by_type(
            self.test_sub_agent.run(
                input="Format the number 67890",
                stream=True,
                verbose=False,
                conversation_id="test-direct-false",
                message_id="msg-2",
            )
        )

        analysis_true = self.analyze_event_sources(events_verbose_true)
        analysis_false = self.analyze_event_sources(events_verbose_false)

        print(f"📊 Direct sub-agent verbose=True START events: {analysis_true['total_start_events']}")
        print(f"📊 Direct sub-agent verbose=False START events: {analysis_false['total_start_events']}")
        print(f"📊 Direct sub-agent verbose=True nested START events: {analysis_true['nested_start_events']}")
        print(f"📊 Direct sub-agent verbose=False nested START events: {analysis_false['nested_start_events']}")

        # Direct execution: root START still emits even when verbose=False; verbose only gates nested events.
        assert analysis_true["total_start_events"] > 0, (
            "Direct sub-agent execution with verbose=True should show START events"
        )

        assert analysis_false["total_start_events"] > 0, (
            "Direct sub-agent execution with verbose=False should still emit root START events"
        )

        assert analysis_false["nested_start_events"] == 0, (
            "Direct sub-agent execution with verbose=False should hide nested START events"
        )

        print("✅ Direct sub-agent execution verbose handling works correctly")


if __name__ == "__main__":
    # Run tests manually for debugging
    test_instance = TestVerboseFixVerification()

    async def run_verification_tests():
        test_instance.setup_method()

        await test_instance.test_verbose_true_shows_start_events()
        await test_instance.test_verbose_false_hides_start_events()
        await test_instance.test_sub_agent_verbose_inheritance()
        test_instance.test_base_agent_request_verbose_default()
        await test_instance.test_direct_sub_agent_execution_verbose()

        print("\n🎉 All verbose fix verification tests passed!")

    asyncio.run(run_verification_tests())
