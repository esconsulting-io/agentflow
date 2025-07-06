"""
Integration tests for agent-tool interactions.

These tests verify that agents can properly interact with tools,
handle tool responses, and maintain conversation flow.
"""

import pytest
from framework.agents.agent import Agent
from framework.tools.tool import Tool
from framework.services import ServiceRegistry
from framework.testing.test_utils import TestServiceFactory, TestDataBuilders


class TestAgentToolIntegration:
    """Test agent and tool integration."""
    
    def setup_method(self):
        """Set up test environment before each test."""
        # Clear any existing services
        ServiceRegistry.clear()
        
        # Set up test services exactly like the working examples
        TestServiceFactory.setup_test_environment()
    
    @pytest.mark.asyncio
    async def test_agent_uses_calculator_tool(self):
        """Test that agent correctly uses calculator tool when asked to calculate."""
        # Create calculator tool exactly like the working examples
        def calculator_tool(operation: str, a: float, b: float) -> str:
            """Perform basic calculations."""
            if operation == "add":
                return f"{a} + {b} = {a + b}"
            elif operation == "multiply":
                return f"{a} × {b} = {a * b}"
            else:
                return f"Unknown operation: {operation}"
        
        calc_tool = Tool(
            name="calculator",
            description="Perform basic math operations",
            func=calculator_tool
        )
        
        # Create agent and register tool
        agent = Agent(name="CalculatorAgent", description="Agent that uses calculator")
        agent.register_tool(calc_tool)
        
        # Create proper tool call using test utilities
        tool_call_obj = TestDataBuilders.build_tool_call_object(
            "calculator",
            {"operation": "add", "a": 5, "b": 3},
            "call_123"
        )
        
        # Set up mock LLM that will trigger tool usage (like the working example)
        from framework.testing.test_utils import MockLLMService
        mock_llm_with_tools = MockLLMService(
            responses=["I'll calculate that for you.", "The result is 8."],
            tool_calls_responses=[[tool_call_obj]]
        )
        
        ServiceRegistry.register('llm_service', mock_llm_with_tools)
        
        # Run agent exactly like the working example
        events = []
        async for event in agent.run(
            input="Please calculate 5 + 3",
            stream=True,
            verbose=True
        ):
            events.append(event)
        
        # Check for tool execution evidence
        content = " ".join([str(e.content) for e in events if hasattr(e, 'content') and e.content])
        has_calculation = "5 + 3 = 8" in content
        
        # Print for debugging
        print(f"\n=== DEBUG INFO ===")
        print(f"Total events: {len(events)}")
        print(f"Content: {content}")
        print(f"Has calculation: {has_calculation}")
        for i, event in enumerate(events):
            print(f"Event {i}: type={event.type}, content={event.content}")
        
        assert has_calculation, f"Expected '5 + 3 = 8' in content, got: {content}" 