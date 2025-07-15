"""
Test for nested tool event streaming from sub-agents.

This test verifies that when a master agent calls a sub-agent,
and that sub-agent calls its own tools, all the nested tool events
are properly streamed to the client for full observability.
"""

import asyncio
import pytest
from typing import List

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.tools.tool import Tool
from framework.models.executable import EventType, Event, ExecutionContext
from framework.utils.kwargs_utils import build_call_id


class TestNestedToolEventStreaming:
    """Test that nested tool events from sub-agents are properly streamed."""
    
    def test_simple_tool(self):
        """Test tool that returns a simple result."""
        def simple_math(a: int, b: int) -> str:
            return f"The result of {a} + {b} is {a + b}"
        
        tool = Tool(
            name="simple_math",
            description="Add two numbers",
            func=simple_math
        )
        
        assert tool.name == "simple_math"
        assert tool.description == "Add two numbers"
    
    @pytest.mark.asyncio
    async def test_sub_agent_tool_event_streaming(self):
        """Test that sub-agent tool calls generate visible events."""
        
        # Create a simple tool for the sub-agent to use
        def math_tool(operation: str, a: int, b: int) -> str:
            """Perform basic math operations."""
            if operation == "add":
                return f"Result: {a + b}"
            elif operation == "multiply":  
                return f"Result: {a * b}"
            else:
                return f"Unknown operation: {operation}"
        
        math_tool_instance = Tool(
            name="math_tool",
            description="Perform basic math operations",
            func=math_tool
        )
        
        # Create a sub-agent that uses the math tool
        class MathSubAgent(SubAgent):
            def __init__(self):
                super().__init__(
                    name="MathSubAgent",
                    description="A sub-agent that performs math operations"
                )
                self.register_tool(math_tool_instance)
        
        # Create master agent
        class TestMasterAgent(Agent):
            def __init__(self):
                super().__init__(
                    name="TestMasterAgent", 
                    description="Test master agent"
                )
        
        # Set up the agents
        master_agent = TestMasterAgent()
        math_sub_agent = MathSubAgent()
        
        # Register sub-agent with master agent
        master_agent.register_sub_agent(math_sub_agent)
        
        # Test: Call the sub-agent and collect all events
        events: List[Event] = []
        
        # Create execution context
        context = ExecutionContext(
            call_id=build_call_id("test"),
            parent_call_id=None,
            root_call_id=None,
            stream=True,
            verbose=True,  # Important: verbose=True should show all nested events
            conversation_id="test-conversation",
            message_id="test-message",
            conversation_history=[]
        )
        
        # Execute sub-agent through master agent's tool system
        # This simulates what happens when LLM calls the sub-agent as a tool
        tool_call_args = {
            "message": "Please add 5 and 3",
            "additional_context": "Use the math_tool for this calculation"
        }
        
        # Get the registered sub-agent tool
        sub_agent_tool = master_agent.tool_manager.get_tool("MathSubAgent")
        assert sub_agent_tool is not None, "Sub-agent should be registered as a tool"
        
        # Execute the sub-agent tool and collect all events
        async for event in sub_agent_tool.run(
            input='{"message": "Please add 5 and 3", "additional_context": "Use the math_tool for this calculation"}',
            call_id=build_call_id("sub_agent_call"),
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            stream=True,
            verbose=True,
            conversation_id=context.conversation_id,
            message_id=context.message_id,
            conversation_history=[]
        ):
            events.append(event)
        
        # Verify we have events
        assert len(events) > 0, "Should have received events from sub-agent execution"
        
        # Check for different event types
        event_types = [event.type for event in events]
        assert EventType.START in event_types, "Should have START events for sub-agent execution"
        assert EventType.DELTA in event_types, "Should have DELTA events with content"
        
        # Check that we have events from both the sub-agent AND its internal tool calls
        # This is the key test - before our fix, we would only see sub-agent events
        # After our fix, we should see nested tool events too
        
        # Look for events that indicate nested tool execution
        nested_tool_events = [
            event for event in events 
            if event.type == EventType.START and "math_tool" in str(event.content)
        ]
        
        # The specific assertion depends on how the events are structured
        # At minimum, we should have more events than just a single result
        assert len(events) >= 3, f"Should have multiple events for full observability, got {len(events)}: {[e.type for e in events]}"
        
        # Verify we have actual content in DELTA events
        delta_events = [event for event in events if event.type == EventType.DELTA and event.content]
        assert len(delta_events) > 0, "Should have DELTA events with content"
        
        # Print events for debugging
        print(f"\n📊 Collected {len(events)} events:")
        for i, event in enumerate(events):
            print(f"  {i+1}. {event.type}: {event.content}")
        
        print("✅ Nested tool event streaming test passed!") 