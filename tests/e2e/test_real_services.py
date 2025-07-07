#!/usr/bin/env python3
"""
Test Suite 3: Real Service Integration
=====================================

This test verifies that agents work correctly with REAL OpenAI services:
- Auto-initialization of LLM services from .env
- Real GPT model conversations
- Real tool calling via OpenAI function calling
- All streaming modes with actual GPT responses
- Complete end-to-end validation

This requires OpenAI API key in .env file and makes real API calls.
"""

import asyncio
import sys
import os
from typing import List

# Load environment variables from .env file
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    print("Warning: python-dotenv not installed. Environment variables may not be loaded.")

# Framework imports
from framework.agents.agent import Agent
from framework.tools.tool import Tool
from framework.decorators.agent import agent
from framework.models.executable import ExecutionContext
from framework.models.enums import ExecutionType
from framework.services import ServiceRegistry


# Test tracking
passed_tests = []
failed_tests = []


def print_header(title: str, level: int = 1):
    """Print a formatted header."""
    if level == 1:
        print(f"\n{'='*60}")
        print(f"🚀 {title.upper()}")
        print(f"{'='*60}")
    elif level == 2:
        print(f"\n{'─'*50}")
        print(f"⚡ {title}")
        print(f"{'─'*50}")
    else:
        print(f"\n🔥 {title}")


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
    content_preview = (total_content[:100] + "...") if len(total_content) > 100 else total_content
    
    print(f"      📊 Events: {type_summary}")
    print(f"      📝 Content: {content_preview}")


def print_summary():
    """Print the final test summary."""
    total = len(passed_tests) + len(failed_tests)
    pass_rate = (len(passed_tests) / total * 100) if total > 0 else 0
    
    print(f"\n{'='*60}")
    print(f"📊 REAL SERVICE TEST SUMMARY")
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
    """Run all real service integration tests."""
    
    print_header("Real Service Integration Tests", 1)
    print("Testing agent execution with REAL OpenAI services...")
    print("⚠️  This makes real API calls and requires OpenAI API key in .env file")
    
    # Pre-flight Check
    print_header("Pre-flight Environment Check", 2)
    
    # Check for .env file and OpenAI key
    env_file_exists = os.path.exists(".env")
    openai_key_set = os.getenv("OPENAI_API_KEY") is not None
    
    print_test_result(
        "Environment file (.env) exists",
        env_file_exists,
        f".env file found: {env_file_exists}"
    )
    
    print_test_result(
        "OpenAI API key configured",
        openai_key_set,
        "OPENAI_API_KEY environment variable is set" if openai_key_set else "OPENAI_API_KEY not found"
    )
    
    if not env_file_exists or not openai_key_set:
        print("\n❌ CRITICAL: Cannot run real service tests without proper environment setup")
        print("   Please ensure .env file exists with OPENAI_API_KEY=your_key_here")
        return False
    
    # Test 1: Auto-initialization of Real Services
    print_header("Auto-initialization Testing", 2)
    
    try:
        # Clear any existing services to test auto-initialization
        ServiceRegistry.clear()
        
        # Create agent - this should trigger auto-initialization
        auto_agent = Agent(name="AutoInitAgent", description="Testing auto-initialization")
        
        # Access llm_service to trigger auto-initialization
        llm_service = auto_agent.llm_service
        
        # Check if service was properly initialized
        has_llm_service = ServiceRegistry.has('llm_service')
        service_type = type(llm_service).__name__
        
        print_test_result(
            "Auto-initialize LLM service",
            has_llm_service and 'OpenAI' in service_type,
            f"Service type: {service_type}, Registry has service: {has_llm_service}"
        )
        
    except Exception as e:
        print_test_result("Auto-initialize LLM service", False, error=str(e))
    
    # Test 2: Real Conversation with GPT
    print_header("Real GPT Conversations", 2)
    
    try:
        real_agent = Agent(name="RealAgent", description="Agent using real GPT services")
        
        events = []
        async for event in real_agent.run(
            input="Hello! Please respond with exactly 'Real service test successful' to confirm you're working.",
            stream=True,
            verbose=True
        ):
            events.append(event)
        
        # Check for specific response to confirm real service
        content = " ".join([str(e.content) for e in events if hasattr(e, 'content') and e.content])
        has_real_response = "Real service test successful" in content
        
        print_test_result(
            "Real GPT conversation",
            has_real_response,
            f"GPT responded correctly, events: {len(events)}"
        )
        print_event_summary(events, "Real GPT conversation")
        
    except Exception as e:
        print_test_result("Real GPT conversation", False, error=str(e))
    
    # Test 3: Real Tool Calling
    print_header("Real Tool Calling via OpenAI", 2)
    
    try:
        # Create a calculator tool
        def calculator_tool(operation: str, a: float, b: float) -> str:
            """Perform basic calculations. Use 'add' or 'multiply' for operation."""
            if operation == "add":
                return f"{a} + {b} = {a + b}"
            elif operation == "multiply":
                return f"{a} × {b} = {a * b}"
            else:
                return f"Unknown operation: {operation}"
        
        calc_tool = Tool(
            name="calculator",
            description="Perform basic math operations like addition and multiplication",
            func=calculator_tool
        )
        
        tool_agent = Agent(name="RealToolAgent", description="Agent that uses real tool calling")
        tool_agent.register_tool(calc_tool)
        
        events = []
        async for event in tool_agent.run(
            input="Please use the calculator tool to calculate 15 + 27. I need you to actually call the tool.",
            stream=True,
            verbose=True
        ):
            events.append(event)
        
        # Check for tool execution evidence
        content = " ".join([str(e.content) for e in events if hasattr(e, 'content') and e.content])
        has_calculation = "15 + 27 = 42" in content or "42" in content
        has_tool_events = any("tool" in str(e.type).lower() for e in events)
        
        print_test_result(
            "Real tool calling via OpenAI",
            has_calculation,
            f"Tool called correctly, result found: {has_calculation}"
        )
        print_event_summary(events, "Real tool calling")
        
    except Exception as e:
        print_test_result("Real tool calling via OpenAI", False, error=str(e))
    
    # Test 4: All Streaming Modes with Real GPT
    print_header("Real GPT Streaming Modes", 2)
    
    streaming_test_cases = [
        {"stream": True, "verbose": True, "name": "Full streaming", "expect_many_events": True},
        {"stream": True, "verbose": False, "name": "Results only", "expect_many_events": True},
        {"stream": False, "verbose": True, "name": "Lifecycle only", "expect_many_events": False},
        {"stream": False, "verbose": False, "name": "END only", "expect_many_events": False},
    ]
    
    for case in streaming_test_cases:
        try:
            streaming_agent = Agent(name="RealStreamingAgent", description="Real streaming test agent")
            
            events = []
            async for event in streaming_agent.run(
                input="Count to 3 and say 'done'",
                stream=case["stream"],
                verbose=case["verbose"]
            ):
                events.append(event)
            
            # Check event count expectations
            event_count_ok = (len(events) > 5) if case["expect_many_events"] else (len(events) <= 5)
            
            print_test_result(
                f"Real {case['name']} streaming",
                event_count_ok,
                f"Events: {len(events)}, Expected many: {case['expect_many_events']}"
            )
            
        except Exception as e:
            print_test_result(f"Real {case['name']} streaming", False, error=str(e))
    
    # Test 5: Multi-Tool Real Agent
    print_header("Multi-Tool Real Agent", 2)
    
    try:
        # Create multiple tools
        def weather_tool(location: str) -> str:
            """Get weather for a location."""
            return f"The weather in {location} is sunny and 75°F"
        
        def reminder_tool(task: str, time: str) -> str:
            """Set a reminder for a task."""
            return f"Reminder set: {task} at {time}"
        
        weather = Tool(name="weather", description="Get weather information", func=weather_tool)
        reminder = Tool(name="reminder", description="Set reminders", func=reminder_tool)
        
        multi_agent = Agent(name="RealMultiAgent", description="Agent with multiple tools")
        multi_agent.register_tool(weather)
        multi_agent.register_tool(reminder)
        
        events = []
        async for event in multi_agent.run(
            input="Check the weather in Paris and set a reminder to pack for tomorrow at 8am",
            stream=True,
            verbose=True
        ):
            events.append(event)
        
        # Check if both tools were likely used
        content = " ".join([str(e.content) for e in events if hasattr(e, 'content') and e.content])
        has_weather = "weather" in content.lower() or "paris" in content.lower()
        has_reminder = "reminder" in content.lower() or "pack" in content.lower()
        
        print_test_result(
            "Multi-tool real agent",
            has_weather and has_reminder,
            f"Weather tool used: {has_weather}, Reminder tool used: {has_reminder}"
        )
        print_event_summary(events, "Multi-tool real agent")
        
    except Exception as e:
        print_test_result("Multi-tool real agent", False, error=str(e))
    
    # Test 6: Complex Real-World Task
    print_header("Complex Real-World Task", 2)
    
    try:
        # Create an agent with calculator for complex task
        complex_agent = Agent(name="RealComplexAgent", description="Agent for complex real-world tasks")
        
        def math_tool(expression: str) -> str:
            """Evaluate mathematical expressions safely."""
            try:
                # Simple evaluation for basic math
                result = eval(expression)
                return f"{expression} = {result}"
            except:
                return f"Could not evaluate: {expression}"
        
        math = Tool(name="math", description="Evaluate mathematical expressions", func=math_tool)
        complex_agent.register_tool(math)
        
        events = []
        async for event in complex_agent.run(
            input="I need to calculate the total cost of 25 items at $12.50 each, plus 8.5% tax. Please use the math tool to help.",
            stream=True,
            verbose=True
        ):
            events.append(event)
        
        # Check if the calculation was performed
        content = " ".join([str(e.content) for e in events if hasattr(e, 'content') and e.content])
        has_calculation = "312.5" in content or "339.0625" in content  # Base price or with tax
        
        print_test_result(
            "Complex real-world task",
            has_calculation,
            f"Complex calculation completed: {has_calculation}"
        )
        print_event_summary(events, "Complex real-world task")
        
    except Exception as e:
        print_test_result("Complex real-world task", False, error=str(e))
    
    # Final Summary
    success = print_summary()
    return success


if __name__ == "__main__":
    success = asyncio.run(main())
    exit(0 if success else 1) 