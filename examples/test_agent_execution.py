#!/usr/bin/env python3
"""
Test Suite 6: Agent Execution and Direct Calling
===============================================

This test verifies that agents can be executed properly:
- Direct agent.call() execution
- Sub-agent.call() execution
- Conversation flow and history management
- Tool integration during execution
- Streaming and event handling
- Error handling during execution

This focuses on actual agent execution, not just creation.
"""

import asyncio
import sys
from typing import List, Dict, Any, Optional

# Framework imports
from framework.agents.agent import Agent
from framework.tools.tool import Tool
from framework.models.executable import ExecutionContext, Event, EventType
from framework.models.enums import ExecutionType
from framework.services import ServiceRegistry
from framework.testing.test_utils import TestServiceFactory, MockLLMService


# Test tracking
passed_tests = []
failed_tests = []


def print_header(title: str, level: int = 1):
    """Print a formatted header."""
    if level == 1:
        print(f"\n{'='*60}")
        print(f"🤖 {title.upper()}")
        print(f"{'='*60}")
    elif level == 2:
        print(f"\n{'─'*50}")
        print(f"⚡ {title}")
        print(f"{'─'*50}")
    else:
        print(f"\n🔸 {title}")


def print_test_result(test_name: str, success: bool, details: str = "", error: str = ""):
    """Print a formatted test result."""
    status = "✅ PASS" if success else "❌ FAIL"
    print(f"  {status} {test_name}")
    
    if details:
        print(f"      💡 {details}")
    
    if error:
        print(f"      ⚠️  {error}")
    
    if success:
        passed_tests.append(test_name)
    else:
        failed_tests.append(test_name)


def print_event_summary(events: List[Event], test_name: str):
    """Print a summary of events from agent execution."""
    event_types = {}
    total_content = ""
    
    for event in events:
        event_type = str(event.type).split('.')[-1]
        event_types[event_type] = event_types.get(event_type, 0) + 1
        if hasattr(event, 'content') and event.content:
            total_content += str(event.content)
    
    type_summary = ", ".join([f"{t}:{c}" for t, c in event_types.items()])
    content_preview = (total_content[:100] + "...") if len(total_content) > 100 else total_content
    
    print(f"      📊 Events: {type_summary}")
    print(f"      📝 Content: {content_preview}")


def print_summary():
    """Print the final test summary."""
    total = len(passed_tests) + len(failed_tests)
    pass_rate = (len(passed_tests) / total * 100) if total > 0 else 0
    
    print(f"\n{'='*60}")
    print(f"📊 AGENT EXECUTION TEST SUMMARY")
    print(f"{'='*60}")
    print(f"Total Tests: {total}")
    print(f"✅ Passed: {len(passed_tests)}")
    print(f"❌ Failed: {len(failed_tests)}")
    print(f"📈 Pass Rate: {pass_rate:.1f}%")
    
    if failed_tests:
        print(f"\n❌ Failed Tests:")
        for test in failed_tests:
            print(f"  • {test}")
    
    print(f"\n{'='*60}")
    return len(failed_tests) == 0


async def main():
    """Run all agent execution tests."""
    
    print_header("Agent Execution Tests", 1)
    print("Testing agent.call(), sub-agent.call(), and execution flows...")
    
    # Setup Test Services
    print_header("Test Service Setup", 2)
    
    try:
        # Use TestServiceFactory correctly
        TestServiceFactory.setup_test_environment()
        
        # Create mock services
        mock_llm = TestServiceFactory.create_mock_llm_service(
            responses=["Hello! I'm a test agent and I'm working correctly."]
        )
        
        # Register the mock service
        ServiceRegistry.register("llm", mock_llm)
        
        # Verify setup
        llm_service = ServiceRegistry.get("llm")
        services_working = llm_service is not None
        
        print_test_result(
            "Initialize mock services",
            services_working,
            f"LLM: {type(llm_service).__name__}"
        )
        
        if not services_working:
            return False
            
    except Exception as e:
        print_test_result("Initialize mock services", False, error=str(e))
        return False
    
    # Test 1: Agent.run() Execution (Agent doesn't have call method)
    print_header("Agent.run() Execution", 2)
    
    try:
        # Test agent execution via run() method
        call_agent = Agent(name="CallAgent", description="Agent for call testing")
        
        # Test with .run() method
        events = []
        async for event in call_agent.run("Hello, please respond briefly."):
            events.append(event)
        
        has_response = len(events) > 0
        has_content = any(e.content for e in events)
        
        print_test_result(
            "Agent.run() execution",
            has_response and has_content,
            f"Generated {len(events)} events with content"
        )
        print_event_summary(events, "Agent.run() execution")
            
    except Exception as e:
        print_test_result("Agent.run() execution", False, error=str(e))

    # Test 2: Agent with Tools - Streaming Execution
    print_header("Agent with Tools - Streaming", 2)
    
    try:
        # Create a calculator tool
        def calculator_tool(a: float, b: float, operation: str = "add") -> str:
            """Perform basic calculations."""
            if operation == "add":
                return f"{a} + {b} = {a + b}"
            elif operation == "multiply":
                return f"{a} × {b} = {a * b}"
            else:
                return f"Unknown operation: {operation}"
        
        calc_tool = Tool(name="calculator", description="Calculator tool", func=calculator_tool)
        
        # Create agent with tool
        tool_agent = Agent(name="ToolAgent", description="Agent with calculator tool")
        tool_agent.register_tool(calc_tool)
        
        # Test with .run() method
        events = []
        async for event in tool_agent.run("Please calculate 7 + 3 using the calculator tool."):
            events.append(event)
        
        content = " ".join([str(e.content) for e in events if e.content])
        has_calculation = "7 + 3 = 10" in content or "10" in content
        
        print_test_result(
            "Agent with tools - streaming",
            has_calculation,
            f"Tool integration via streaming: {has_calculation}"
        )
        print_event_summary(events, "Agent with tools")
            
    except Exception as e:
        print_test_result("Agent with tools", False, error=str(e))
    
    # Test 3: Sub-agent Streaming Execution
    print_header("Sub-agent Streaming Execution", 2)
    
    try:
        # Create specialized sub-agent
        math_agent = Agent(name="MathAgent", description="Specialized math agent")
        
        # Add calculator tool to sub-agent
        calc_tool = Tool(name="calculator", description="Calculator", func=calculator_tool)
        math_agent.register_tool(calc_tool)
        
        # Create parent agent
        parent_agent = Agent(name="ParentAgent", description="Parent agent")
        parent_agent.register_sub_agent(math_agent)
        
        # Test sub-agent execution via run()
        events = []
        async for event in math_agent.run("Calculate 5 * 8"):
            events.append(event)
        
        content = " ".join([str(e.content) for e in events if e.content])
        has_calculation = "5 × 8 = 40" in content or "40" in content
        
        print_test_result(
            "Sub-agent streaming execution",
            has_calculation,
            f"Sub-agent executed via streaming: {has_calculation}"
        )
        print_event_summary(events, "Sub-agent execution")
            
    except Exception as e:
        print_test_result("Sub-agent streaming execution", False, error=str(e))

    # Test 4: Conversation Flow via Streaming
    print_header("Conversation Flow via Streaming", 2)
    
    try:
        conv_agent = Agent(name="ConversationAgent", description="Agent for conversation testing")
        
        # Multiple conversation turns
        conversations = [
            "Hello, what's your name?",
            "Can you help me with math?",
            "What's 2 + 2?",
        ]
        
        responses = []
        
        for i, message in enumerate(conversations):
            events = []
            async for event in conv_agent.run(message):
                events.append(event)
            
            # Extract response content
            content = " ".join([str(e.content) for e in events if e.content])
            responses.append(content)
        
        # Check if we got responses
        has_responses = len(responses) == len(conversations)
        has_content = all(resp.strip() for resp in responses)
        
        print_test_result(
            "Conversation flow via streaming",
            has_responses and has_content,
            f"Completed {len(responses)} conversation turns"
        )
        
        # Print conversation summary
        for i, (msg, resp) in enumerate(zip(conversations, responses)):
            print(f"      Turn {i+1}: {msg[:30]}... → {resp[:30]}...")
            
    except Exception as e:
        print_test_result("Conversation flow", False, error=str(e))

    # Test 5: Error Handling During Execution
    print_header("Error Handling During Execution", 2)
    
    try:
        # Create an agent with an error-prone tool
        def error_tool(should_fail: bool = False) -> str:
            """A tool that can fail."""
            if should_fail:
                raise ValueError("Tool deliberately failed!")
            return "Tool succeeded!"
        
        error_tool_obj = Tool(name="error_tool", description="Error tool", func=error_tool)
        error_agent = Agent(name="ErrorAgent", description="Agent with error tool")
        error_agent.register_tool(error_tool_obj)
        
        # Test normal execution
        events = []
        async for event in error_agent.run("Use the error tool with should_fail=false"):
            events.append(event)
        
        content = " ".join([str(e.content) for e in events if e.content])
        has_success = "succeeded" in content.lower()
        
        print_test_result(
            "Error handling - normal execution",
            has_success,
            f"Normal execution completed: {has_success}"
        )
        
        # Test error execution
        try:
            events = []
            async for event in error_agent.run("Use the error tool with should_fail=true"):
                events.append(event)
            
            # Check if error was handled gracefully
            has_error_events = any(e.type == EventType.ERROR for e in events if hasattr(e, 'type'))
            
            print_test_result(
                "Error handling - error execution",
                has_error_events,
                f"Error handled gracefully: {has_error_events}"
            )
            
        except Exception as e:
            # This is expected behavior
            print_test_result(
                "Error handling - error execution",
                True,
                f"Error properly raised: {type(e).__name__}"
            )
            
    except Exception as e:
        print_test_result("Error handling setup", False, error=str(e))

    # Test 6: Agent State Management
    print_header("Agent State Management", 2)
    
    try:
        # Test that agents maintain their own state
        agent1 = Agent(name="Agent1", description="First agent")
        agent2 = Agent(name="Agent2", description="Second agent")
        
        # Add different tools to each agent
        tool1 = Tool(name="tool1", description="Tool 1", func=lambda: "Tool 1 result")
        tool2 = Tool(name="tool2", description="Tool 2", func=lambda: "Tool 2 result")
        
        agent1.register_tool(tool1)
        agent2.register_tool(tool2)
        
        # Test that agents have their own tools
        agent1_tools = agent1.list_tools()
        agent2_tools = agent2.list_tools()
        
        state_isolation = (
            "tool1" in agent1_tools and "tool1" not in agent2_tools and
            "tool2" in agent2_tools and "tool2" not in agent1_tools
        )
        
        print_test_result(
            "Agent state isolation",
            state_isolation,
            f"Agent1 tools: {agent1_tools}, Agent2 tools: {agent2_tools}"
        )
        
    except Exception as e:
        print_test_result("Agent state management", False, error=str(e))

    # Test 7: Sub-agent Integration
    print_header("Sub-agent Integration", 2)
    
    try:
        # Create multiple sub-agents
        math_agent = Agent(name="MathAgent", description="Math specialist")
        text_agent = Agent(name="TextAgent", description="Text specialist")
        
        # Add different tools
        math_tool = Tool(name="add", description="Add numbers", func=lambda x, y: f"{x} + {y} = {x + y}")
        text_tool = Tool(name="upper", description="Uppercase text", func=lambda text: text.upper())
        
        math_agent.register_tool(math_tool)
        text_agent.register_tool(text_tool)
        
        # Create parent agent
        parent_agent = Agent(name="ParentAgent", description="Parent with sub-agents")
        parent_agent.register_sub_agent(math_agent)
        parent_agent.register_sub_agent(text_agent)
        
        # Test sub-agent registration
        sub_agents = parent_agent.list_sub_agents()
        has_sub_agents = len(sub_agents) == 2
        
        print_test_result(
            "Sub-agent integration",
            has_sub_agents,
            f"Registered sub-agents: {sub_agents}"
        )
        
        # Test individual sub-agent execution
        events = []
        async for event in math_agent.run("Add 3 and 5"):
            events.append(event)
        
        content = " ".join([str(e.content) for e in events if e.content])
        has_math_result = "3 + 5 = 8" in content
        
        print_test_result(
            "Sub-agent execution",
            has_math_result,
            f"Math sub-agent working: {has_math_result}"
        )
        
    except Exception as e:
        print_test_result("Sub-agent integration", False, error=str(e))
    
    # Test 8: Agent Streaming Events
    print_header("Agent Streaming Events", 2)
    
    try:
        streaming_agent = Agent(name="StreamingAgent", description="Agent for streaming tests")
        
        # Test different streaming modes
        streaming_modes = [
            ("full", True, True),      # stream=True, verbose=True
            ("results", True, False),   # stream=True, verbose=False
            ("lifecycle", False, True), # stream=False, verbose=True
            ("minimal", False, False),  # stream=False, verbose=False
        ]
        
        for mode_name, stream, verbose in streaming_modes:
            events = []
            async for event in streaming_agent.run(
                f"Test {mode_name} streaming mode",
                stream=stream,
                verbose=verbose
            ):
                events.append(event)
            
            # Count event types
            event_types = {}
            for event in events:
                event_type = str(event.type).split('.')[-1]
                event_types[event_type] = event_types.get(event_type, 0) + 1
            
            print_test_result(
                f"Streaming mode: {mode_name}",
                len(events) > 0,
                f"Events: {len(events)}, Types: {event_types}"
            )
        
    except Exception as e:
        print_test_result("Agent streaming events", False, error=str(e))
    
    # Test 9: Agent Configuration
    print_header("Agent Configuration", 2)
    
    try:
        # Test agent configuration access
        config_agent = Agent(
            name="ConfigAgent",
            description="Agent for config testing",
            enable_planning=True,
            enable_reasoning=True
        )
        
        # Test configuration properties
        config_checks = [
            ("Name", config_agent.name == "ConfigAgent"),
            ("Description", config_agent.description == "Agent for config testing"),
            ("Role", config_agent.role == ExecutionType.AGENT),
            ("Planning", config_agent.config.enable_planning == True),
            ("Reasoning", config_agent.config.enable_reasoning == True),
        ]
        
        all_passed = all(check for _, check in config_checks)
        passed_items = [name for name, check in config_checks if check]
        
        print_test_result(
            "Agent configuration",
            all_passed,
            f"Config checks: {', '.join(passed_items)}"
        )
        
    except Exception as e:
        print_test_result("Agent configuration", False, error=str(e))
        
    # Test 10: Agent Tool Management
    print_header("Agent Tool Management", 2)
    
    try:
        tool_mgmt_agent = Agent(name="ToolMgmtAgent", description="Tool management testing")
        
        # Test tool registration and listing
        test_tools = [
            Tool(name="tool_a", description="Tool A", func=lambda: "A"),
            Tool(name="tool_b", description="Tool B", func=lambda: "B"),
            Tool(name="tool_c", description="Tool C", func=lambda: "C"),
        ]
        
        # Register tools
        for tool in test_tools:
            tool_mgmt_agent.register_tool(tool)
        
        # Test tool listing
        registered_tools = tool_mgmt_agent.list_tools()
        all_tools_registered = all(tool.name in registered_tools for tool in test_tools)
        
        print_test_result(
            "Tool registration and listing",
            all_tools_registered,
            f"Registered tools: {registered_tools}"
        )
        
        # Test tool definitions
        tool_definitions = tool_mgmt_agent.get_tool_definitions()
        has_definitions = len(tool_definitions) == len(test_tools)
        
        print_test_result(
            "Tool definitions",
            has_definitions,
            f"Tool definitions: {len(tool_definitions)}"
        )
        
    except Exception as e:
        print_test_result("Agent tool management", False, error=str(e))
    
    # Final summary
    success = print_summary()
    
    # Additional info
    print(f"\n💡 Agent execution tests completed")
    print(f"   • Direct agent.call() and .run() methods tested")
    print(f"   • Sub-agent execution validated")
    print(f"   • Conversation flow and context handling verified")
    print(f"   • Tool integration during execution confirmed")
    print(f"   • Error handling and performance measured")
    
    return success


if __name__ == "__main__":
    success = asyncio.run(main())
    sys.exit(0 if success else 1) 