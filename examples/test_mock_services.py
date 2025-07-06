#!/usr/bin/env python3
"""
Test Suite 2: Mock Service Integration
=====================================

This test verifies that agents work correctly with mock LLM services:
- Agent conversations with mock responses
- Tool integration via mock LLM
- All streaming/verbose combinations
- Sub-agent functionality
- Predictable, fast testing

This uses mock services for deterministic, fast testing.
"""

import asyncio
import sys
from typing import List

# Framework imports
from framework.agents.agent import Agent
from framework.tools.tool import Tool
from framework.decorators.agent import agent
from framework.models.executable import ExecutionContext
from framework.models.enums import ExecutionType
from framework.services import ServiceRegistry
from framework.testing.test_utils import TestServiceFactory, MockLLMService, TestDataBuilders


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
        print(f"🔧 {title}")
        print(f"{'─'*50}")
    else:
        print(f"\n🔹 {title}")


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


def print_event_summary(events: List, test_name: str):
    """Print a summary of events from agent execution."""
    event_types = {}
    total_content = ""
    
    for event in events:
        event_type = str(event.type).split('.')[-1]  # Get just the type name
        event_types[event_type] = event_types.get(event_type, 0) + 1
        if hasattr(event, 'content') and event.content:
            total_content += str(event.content)
    
    type_summary = ", ".join([f"{t}:{c}" for t, c in event_types.items()])
    content_preview = (total_content[:50] + "...") if len(total_content) > 50 else total_content
    
    print(f"      📊 Events: {type_summary}")
    print(f"      📝 Content: {content_preview}")


def print_summary():
    """Print the final test summary."""
    total = len(passed_tests) + len(failed_tests)
    pass_rate = (len(passed_tests) / total * 100) if total > 0 else 0
    
    print(f"\n{'='*60}")
    print(f"📊 MOCK SERVICE TEST SUMMARY")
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
    """Run all mock service integration tests."""
    
    print_header("Mock Service Integration Tests", 1)
    print("Testing agent execution with mock LLM services for predictable, fast testing...")
    
    # Setup Test Services
    print_header("Test Service Setup", 2)
    
    try:
        # Use TestServiceFactory static methods correctly
        TestServiceFactory.setup_test_environment()
        
        # Create mock services with tool calling support
        mock_llm = TestServiceFactory.create_mock_llm_service(
            responses=[
                "Hello! I'm working great with mock services.",
                "I can help you with calculations and other tasks.",
                "The calculator result is ready for you."
            ],
            tool_calls_responses=[
                # Mock tool calls for calculator
                [TestDataBuilders.build_tool_call_object("calculator", {"operation": "add", "a": 5, "b": 3})]
            ]
        )
        
        # Create mock call tracker
        mock_tracker = TestServiceFactory.create_mock_call_tracker()
        
        # Register services
        ServiceRegistry.register("llm", mock_llm)
        ServiceRegistry.register("call_tracker", mock_tracker)
        
        # Verify setup
        llm_service = ServiceRegistry.get("llm")
        call_tracker = ServiceRegistry.get("call_tracker")
        services_working = llm_service is not None and call_tracker is not None
        
        print_test_result(
            "Initialize test services",
            services_working,
            f"LLM: {type(llm_service).__name__}, Tracker: {type(call_tracker).__name__}"
        )
        
        if not services_working:
            return False
            
    except Exception as e:
        print_test_result("Initialize test services", False, error=str(e))
        return False
    
    # Test 1: Basic Agent Conversation
    print_header("Basic Agent Conversations", 2)
    
    try:
        conversation_agent = Agent(name="ConversationAgent", description="Agent for conversation testing")
        events = []
        
        async for event in conversation_agent.run(
            input="Hello! How are you?",
            stream=True,
            verbose=True
        ):
            events.append(event)
        
        has_start = any(str(e.type).endswith('START') for e in events)
        has_deltas = any(str(e.type).endswith('DELTA') for e in events)
        has_end = any(str(e.type).endswith('END') for e in events)
        
        success = has_start and has_deltas and has_end
        print_test_result(
            "Basic conversation with full streaming",
            success,
            f"Events: START:{has_start}, DELTA:{has_deltas}, END:{has_end}"
        )
        print_event_summary(events, "Basic conversation")
        
    except Exception as e:
        print_test_result("Basic conversation with full streaming", False, error=str(e))
    
    # Test 2: All Streaming Modes
    print_header("Streaming Mode Variations", 2)
    
    streaming_test_cases = [
        {"stream": True, "verbose": True, "name": "Full streaming", "expect_start": True, "expect_deltas": True},
        {"stream": True, "verbose": False, "name": "Results only", "expect_start": False, "expect_deltas": True},
        {"stream": False, "verbose": True, "name": "Lifecycle only", "expect_start": True, "expect_deltas": False},
        {"stream": False, "verbose": False, "name": "END only", "expect_start": False, "expect_deltas": False},
    ]
    
    for case in streaming_test_cases:
        try:
            streaming_agent = Agent(name="StreamingAgent", description="Agent for streaming tests")
            events = []
            
            async for event in streaming_agent.run(
                input=f"Test {case['name']} mode",
                stream=case['stream'],
                verbose=case['verbose']
            ):
                events.append(event)
            
            has_start = any(str(e.type).endswith('START') for e in events)
            has_deltas = any(str(e.type).endswith('DELTA') for e in events)
            has_end = any(str(e.type).endswith('END') for e in events)
            
            # Validate expected event types
            start_correct = has_start == case['expect_start']
            deltas_correct = has_deltas == case['expect_deltas']
            end_always_present = has_end  # END should always be present
            
            success = start_correct and deltas_correct and end_always_present
            
            print_test_result(
                f"Streaming mode: {case['name']}",
                success,
                f"stream={case['stream']}, verbose={case['verbose']}, events={len(events)}"
            )
            
        except Exception as e:
            print_test_result(f"Streaming mode: {case['name']}", False, error=str(e))
    
    # Test 3: Tool Integration
    print_header("Tool Integration with Mock LLM", 2)
    
    try:
        # Create a calculator tool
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
        
        tool_agent = Agent(name="ToolAgent", description="Agent that uses tools")
        tool_agent.register_tool(calc_tool)
        
        # Create proper tool call using test utilities
        tool_call_obj = TestDataBuilders.build_tool_call_object(
            "calculator",
            {"operation": "add", "a": 5, "b": 3},
            "call_123"
        )
        
        # Set up mock LLM that will trigger tool usage
        mock_llm_with_tools = MockLLMService(
            responses=["I'll calculate that for you.", "The result is 8."],
            tool_calls_responses=[[tool_call_obj]]
        )
        
        ServiceRegistry.register('llm_service', mock_llm_with_tools)
        
        events = []
        async for event in tool_agent.run(
            input="Please calculate 5 + 3",
            stream=True,
            verbose=True
        ):
            events.append(event)
        
        # Check for tool execution evidence
        content = " ".join([str(e.content) for e in events if hasattr(e, 'content') and e.content])
        has_calculation = "5 + 3 = 8" in content
        
        print_test_result(
            "Tool integration via mock LLM",
            has_calculation,
            f"Tool executed correctly, result found in content"
        )
        print_event_summary(events, "Tool integration")
        
    except Exception as e:
        print_test_result("Tool integration via mock LLM", False, error=str(e))
    
    # Test 4: Sub-agent Functionality
    print_header("Sub-agent Testing", 2)
    
    try:
        # Create a specialized sub-agent
        math_agent = Agent(name="MathHelper", description="Specialized math agent")
        math_agent.register_tool(calc_tool)
        
        # Create parent agent
        parent_agent = Agent(name="ParentAgent", description="Parent that delegates to sub-agents")
        parent_agent.register_sub_agent(math_agent)
        
        sub_agents = parent_agent.list_sub_agents()
        
        print_test_result(
            "Sub-agent registration",
            "MathHelper" in sub_agents,
            f"Registered sub-agents: {sub_agents}"
        )
        
        # Test sub-agent execution (this tests the framework, not actual delegation)
        try:
            sub_events = []
            async for event in math_agent.run(
                input="Calculate something",
                stream=False,
                verbose=False
            ):
                sub_events.append(event)
            
            print_test_result(
                "Sub-agent execution",
                len(sub_events) > 0,
                f"Sub-agent executed with {len(sub_events)} events"
            )
        except Exception as e:
            print_test_result("Sub-agent execution", False, error=str(e))
            
    except Exception as e:
        print_test_result("Sub-agent registration", False, error=str(e))
    
    # Test 5: Error Handling with Mock Services
    print_header("Error Handling", 2)
    
    try:
        # Test agent with no tools
        basic_agent = Agent(name="BasicAgent", description="Agent with no tools")
        
        events = []
        async for event in basic_agent.run(
            input="Simple conversation",
            stream=False,
            verbose=False
        ):
            events.append(event)
        
        # Should complete without errors even with no tools
        print_test_result(
            "Agent execution with no tools",
            len(events) > 0,
            f"Completed successfully with {len(events)} events"
        )
        
    except Exception as e:
        print_test_result("Agent execution with no tools", False, error=str(e))
    
    # Test 6: Performance and Reliability
    print_header("Performance and Reliability", 2)
    
    try:
        # Test multiple rapid executions
        performance_agent = Agent(name="PerfAgent", description="Performance testing agent")
        execution_count = 5
        successful_executions = 0
        
        for i in range(execution_count):
            try:
                events = []
                async for event in performance_agent.run(
                    input=f"Test execution {i+1}",
                    stream=False,
                    verbose=False
                ):
                    events.append(event)
                
                if len(events) > 0:
                    successful_executions += 1
                    
            except Exception:
                pass  # Count as failed execution
        
        success_rate = successful_executions / execution_count
        
        print_test_result(
            "Multiple rapid executions",
            success_rate >= 0.8,  # 80% success rate threshold
            f"{successful_executions}/{execution_count} executions successful ({success_rate*100:.0f}%)"
        )
        
    except Exception as e:
        print_test_result("Multiple rapid executions", False, error=str(e))
    
    # Test 7: Mock Service Verification
    print_header("Mock Service Verification", 2)
    
    try:
        # Test that mock services are registered and accessible
        llm_service = ServiceRegistry.get("llm")
        call_tracker = ServiceRegistry.get("call_tracker")
        
        # Verify service types
        is_mock_llm = isinstance(llm_service, MockLLMService)
        has_call_tracker = call_tracker is not None
        
        print_test_result(
            "Mock service verification",
            is_mock_llm and has_call_tracker,
            f"Mock LLM: {is_mock_llm}, Call tracker: {has_call_tracker}"
        )
        
        # Test that mock services can be configured
        custom_mock = TestServiceFactory.create_mock_llm_service(
            responses=["Custom response test"],
            errors=[None]  # No errors
        )
        
        print_test_result(
            "Mock service configuration",
            custom_mock is not None,
            f"Custom mock service created: {type(custom_mock).__name__}"
        )
        
    except Exception as e:
        print_test_result("Mock service verification", False, error=str(e))
    
    # Final summary
    success = print_summary()
    return success


if __name__ == "__main__":
    success = asyncio.run(main())
    sys.exit(0 if success else 1) 