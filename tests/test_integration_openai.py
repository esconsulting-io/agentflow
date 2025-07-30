#!/usr/bin/env python3
"""
REAL OpenAI Integration Tests - Critical API Validation

This module contains tests that validate the REAL OpenAI integration functionality:
- Direct OpenAI API calls through our framework
- Agent conversations with real OpenAI responses  
- Tool execution with real LLM function calling
- Complete end-to-end workflow validation

🚨 CRITICAL: These tests use REAL OpenAI API services and MUST be allowed to fail
when there are actual issues. The purpose is to catch real problems, not pass tests.

Requirements:
- OPENAI_API_KEY environment variable
- Active internet connection
- Sufficient OpenAI API quota
"""

import asyncio
import json
import os
import sys
import time
from typing import List, Dict, Any, Optional, Literal

# Load environment variables from .env file
from dotenv import load_dotenv
load_dotenv()

# Add parent directory to path for imports
current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(current_dir)
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)

# Core imports after environment setup
from openai import AsyncOpenAI
from framework.llm.llm_service import OpenAICompletionService
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.tools.tool import Tool
from framework.decorators.agent import agent
from framework.decorators.tool import tool
from framework.decorators.sub_agent import sub_agent
from framework.models.executable import Event, EventType
from framework.services import ServiceRegistry
from tests.utils.mock_services import MockLLMService

print(f"🚀 Fast Real OpenAI Integration Tests")
print("=" * 60)
print("🎯 Optimized for speed while maintaining quality")
print("⚡ Expected execution time: 2-3 minutes")

# ========================================
# FAST TEST CONFIGURATION
# ========================================

# Optimized configuration for speed
FAST_CONFIG = {
    "max_tokens": 150,  # Reduced from 500-1000
    "temperature": 0.1,  # Lower for more consistent/faster responses
    "timeout": 30,       # Reduced from 60
    "max_events": 10,    # Limit events collected per test
    "verbose_output": True
}

print(f"🚀 Fast Real OpenAI Integration Tests")
print(f"═" * 60)
print(f"🎯 Optimized for speed while maintaining quality")
print(f"⚡ Expected execution time: 2-3 minutes")
print(f"🔧 Configuration: {FAST_CONFIG}")

# ========================================
# CRITICAL ERROR DETECTION
# ========================================

class CriticalError(Exception):
    """Exception for critical test failures that should stop execution."""
    pass

class FastTestValidator:
    """Streamlined validator focused on critical errors only."""
    
    def __init__(self):
        self.critical_patterns = [
            "OpenAI API error",
            "Authentication failed", 
            "Rate limit exceeded",
            "Tool execution failed",
            "Parameter validation failed",
            "LLM service not available",
            "ServiceUnavailableError",
            "ConnectionError",
            "Timeout"
        ]
        self.detected_errors = []
    
    def validate_events(self, events: List[Event], test_name: str) -> bool:
        """Validate events for critical errors."""
        for event in events:
            content_str = str(event.content)
            
            # Check for critical error patterns
            for pattern in self.critical_patterns:
                if pattern.lower() in content_str.lower():
                    self.detected_errors.append(f"{test_name}: {pattern} - {content_str[:100]}")
                    return False
            
            # Check for error event types
            if event.type == EventType.ERROR:
                self.detected_errors.append(f"{test_name}: ERROR event - {content_str[:100]}")
                return False
        
        return True
    
    def has_critical_errors(self) -> bool:
        """Check if any critical errors were detected."""
        return len(self.detected_errors) > 0
    
    def get_error_summary(self) -> str:
        """Get summary of detected errors."""
        if not self.detected_errors:
            return "No critical errors detected"
        
        return f"Critical errors detected:\n" + "\n".join(f"  - {error}" for error in self.detected_errors)

# Global validator instance
validator = FastTestValidator()

# ========================================
# OPTIMIZED TOOLS AND AGENTS
# ========================================

@tool
def fast_calculator(operation: Literal["add", "subtract", "multiply", "divide"], a: float, b: float) -> str:
    """Fast calculator tool for testing."""
    if operation == "add":
        result = a + b
    elif operation == "subtract":
        result = a - b
    elif operation == "multiply":
        result = a * b
    elif operation == "divide":
        if b == 0:
            raise ValueError("Division by zero")
        result = a / b
    else:
        raise ValueError(f"Unsupported operation: {operation}")
    
    return f"Result: {result}"

@tool
def fast_analyzer(data: str, analysis_type: Literal["summary", "keywords"] = "summary") -> str:
    """Fast data analyzer tool."""
    if analysis_type == "summary":
        return f"Summary: {data[:50]}... (analyzed)"
    else:
        return f"Keywords: analysis, data, {data[:20]}"

@sub_agent(name="FastHelper", description="Fast helper for testing")
class FastHelperSubAgent(SubAgent):
    """Fast sub-agent for testing."""
    pass

# ========================================
# UTILITY FUNCTIONS
# ========================================

def print_section(title: str):
    """Print formatted section header."""
    if FAST_CONFIG["verbose_output"]:
        print(f"\n{'='*60}")
        print(f"🧪 {title}")
        print(f"{'='*60}")

def print_test(test_name: str):
    """Print test header."""
    if FAST_CONFIG["verbose_output"]:
        print(f"\n🔍 {test_name}")

def print_result(message: str, success: bool = True):
    """Print test result."""
    if FAST_CONFIG["verbose_output"]:
        symbol = "✅" if success else "❌"
        print(f"   {symbol} {message}")

async def collect_events_fast(generator, timeout=FAST_CONFIG["timeout"]):
    """Collect events from an async generator with timeout and proper cleanup."""
    events = []
    generator_task = None
    
    try:
        # Create a task for the generator
        async def collect_from_generator():
            async for event in generator:
                events.append(event)
        
        generator_task = asyncio.create_task(collect_from_generator())
        
        # Wait for completion with timeout
        await asyncio.wait_for(generator_task, timeout=timeout)
        
    except asyncio.TimeoutError:
        # Cancel the generator task if it times out
        if generator_task and not generator_task.done():
            generator_task.cancel()
            try:
                await generator_task
            except asyncio.CancelledError:
                pass
        
        # Close the generator properly
        if hasattr(generator, 'aclose'):
            try:
                await generator.aclose()
            except Exception:
                pass
        
        raise
    
    except Exception as e:
        # Ensure generator is closed on any exception
        if generator_task and not generator_task.done():
            generator_task.cancel()
            try:
                await generator_task
            except asyncio.CancelledError:
                pass
        
        # Close the generator properly
        if hasattr(generator, 'aclose'):
            try:
                await generator.aclose()
            except Exception:
                pass
        
        raise
    
    return events

def measure_time(func):
    """Decorator to measure execution time."""
    import functools
    
    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        start_time = time.time()
        result = await func(*args, **kwargs)
        duration = time.time() - start_time
        print(f"   ⏱️  {func.__name__}: {duration:.1f}s")
        return result
    return wrapper

# ========================================
# CORE FAST TESTS
# ========================================

@measure_time
async def test_fast_basic_conversation():
    """Test 1: Basic conversation handling."""
    print_test("Basic conversation handling")
    
    try:
        agent = Agent(
            name="FastBasicAgent",
            description="Fast agent for basic conversation testing",
            llm_config={"max_tokens": FAST_CONFIG["max_tokens"], "temperature": FAST_CONFIG["temperature"]}
        )
        
        events = await collect_events_fast(agent.run(
            input="Hello! Please respond with exactly 'Test successful'",
            stream=False,
            verbose=False
        ))
        
        # Validate events
        if not validator.validate_events(events, "basic_conversation"):
            raise CriticalError("Event validation failed")
        
        # Check for meaningful response
        if len(events) == 0:
            raise CriticalError("No events received")
        
        final_content = str(events[-1].content)
        if len(final_content.strip()) < 5:
            raise CriticalError("Response too short")
        
        print_result("Basic conversation successful")
        
    except Exception as e:
        print_result(f"Basic conversation failed: {e}", False)
        raise

@measure_time
async def test_fast_tool_calling():
    """Test 2: Tool calling functionality."""
    print_test("Tool calling functionality")
    
    try:
        agent = Agent(
            name="FastToolAgent",
            description="Fast agent for tool testing",
            llm_config={"max_tokens": FAST_CONFIG["max_tokens"], "temperature": FAST_CONFIG["temperature"]}
        )
        
        # Create unique tool instance
        import uuid
        import copy
        
        calc_tool = copy.deepcopy(fast_calculator._tool)
        calc_tool._id = str(uuid.uuid4())
        calc_tool.name = f"fast_tool_calculator_{id(agent)}"
        
        agent.register_tool(calc_tool)
        
        events = await collect_events_fast(agent.run(
            input="Please calculate 15 + 27 using the calculator",
            stream=False,
            verbose=True
        ))
        
        # Validate events
        if not validator.validate_events(events, "tool_calling"):
            raise CriticalError("Event validation failed")
        
        # Check for tool usage
        tool_used = False
        for event in events:
            content_str = str(event.content)
            if "fast_calculator" in content_str or "42" in content_str:
                tool_used = True
                break
        
        if not tool_used:
            raise CriticalError("Tool was not used")
        
        print_result("Tool calling successful")
        
    except Exception as e:
        print_result(f"Tool calling failed: {e}", False)
        raise

@measure_time
async def test_fast_streaming():
    """Test 3: Streaming functionality."""
    print_test("Streaming functionality")
    
    try:
        agent = Agent(
            name="FastStreamAgent",
            description="Fast agent for streaming testing",
            llm_config={"max_tokens": FAST_CONFIG["max_tokens"], "temperature": FAST_CONFIG["temperature"]}
        )
        
        events = await collect_events_fast(agent.run(
            input="Tell me about AI in 2 sentences",
            stream=True,
            verbose=True
        ))
        
        # Validate events
        if not validator.validate_events(events, "streaming"):
            raise CriticalError("Event validation failed")
        
        # Check for streaming events
        delta_events = [e for e in events if e.type == EventType.DELTA]
        if len(delta_events) < 2:
            raise CriticalError("Not enough streaming events")
        
        print_result("Streaming successful")
        
    except Exception as e:
        print_result(f"Streaming failed: {e}", False)
        raise

@measure_time
async def test_fast_error_handling():
    """Test 4: Error handling."""
    print_test("Error handling")
    
    try:
        agent = Agent(
            name="FastErrorAgent",
            description="Fast agent for error testing",
            llm_config={"max_tokens": FAST_CONFIG["max_tokens"], "temperature": FAST_CONFIG["temperature"]}
        )
        
        # Create unique tool instance
        import uuid
        import copy
        
        calc_tool = copy.deepcopy(fast_calculator._tool)
        calc_tool._id = str(uuid.uuid4())
        calc_tool.name = f"fast_error_calculator_{id(agent)}"
        
        agent.register_tool(calc_tool)
        
        # Test with division by zero
        events = await collect_events_fast(agent.run(
            input="Please divide 10 by 0 using the calculator",
            stream=False,
            verbose=True
        ))
        
        # Should handle error gracefully
        error_handled = False
        for event in events:
            content_str = str(event.content)
            if "error" in content_str.lower() or "cannot" in content_str.lower() or "division by zero" in content_str.lower():
                error_handled = True
                break
        
        if not error_handled:
            raise CriticalError("Error was not handled properly")
        
        print_result("Error handling successful")
        
    except Exception as e:
        print_result(f"Error handling failed: {e}", False)
        raise

@measure_time
async def test_fast_capabilities():
    """Test 5: Agent capabilities - simplified test."""
    print_test("Agent capabilities")
    
    try:
        # Create agent with basic functionality
        agent = Agent(
            name="FastCapabilityAgent",
            description="Fast agent for capability testing",
            llm_config={"max_tokens": FAST_CONFIG["max_tokens"], "temperature": FAST_CONFIG["temperature"]}
        )
        
        # Add a simple tool to test tool calling capability
        import uuid
        import copy
        
        calc_tool = copy.deepcopy(fast_calculator._tool)
        calc_tool._id = str(uuid.uuid4())
        calc_tool.name = f"fast_capability_calculator_{id(agent)}"
        
        agent.register_tool(calc_tool)
        
        # Test basic agent functionality with tool calling
        events = await collect_events_fast(agent.run(
            input="Use the fast_calculator to add 2 and 2",
            stream=True,
            verbose=True
        ))
        
        if not validator.validate_events(events, "capabilities"):
            raise CriticalError("Event validation failed")
        
        if len(events) == 0:
            raise CriticalError("No events received from agent")
        
        # Check that tool was called and agent provided correct response
        tool_called = False
        has_response = False
        
        for event in events:
            # Check for tool START event (indicates tool was called)
            if (event.type == EventType.START and 
                hasattr(event, 'content') and 
                isinstance(event.content, dict) and 
                event.content.get('name') == 'fast_calculator'):
                tool_called = True
            
            # Check for correct mathematical response
            if event.type == EventType.DELTA and event.content:
                content_str = str(event.content)
                if "4" in content_str or "four" in content_str.lower():
                    has_response = True
        
        if not tool_called:
            raise CriticalError("Agent did not call the tool")
        
        if not has_response:
            raise CriticalError("Agent did not provide expected mathematical response")
        
        print_result("Capabilities successful")
        
    except Exception as e:
        print_result(f"Capabilities failed: {e}", False)
        raise

@measure_time
async def test_fast_parameter_validation():
    """Test 6: Parameter validation."""
    print_test("Parameter validation")
    
    try:
        @tool
        def strict_tool(name: str, age: int, active: bool = True) -> str:
            """Tool with strict parameter validation."""
            return f"Validated: {name}, {age}, {active}"
        
        agent = Agent(
            name="FastValidationAgent",
            description="Fast agent for validation testing",
            llm_config={"max_tokens": FAST_CONFIG["max_tokens"], "temperature": FAST_CONFIG["temperature"]}
        )
        
        # Create unique tool instance
        import uuid
        import copy
        
        strict_tool_instance = copy.deepcopy(strict_tool._tool)
        strict_tool_instance._id = str(uuid.uuid4())
        strict_tool_instance.name = f"fast_validation_strict_{id(agent)}"
        
        agent.register_tool(strict_tool_instance)
        
        events = await collect_events_fast(agent.run(
            input="Use the strict tool with name='John', age=25",
            stream=False,
            verbose=True
        ))
        
        if not validator.validate_events(events, "parameter_validation"):
            raise CriticalError("Event validation failed")
        
        # Check for tool usage
        validation_success = False
        for event in events:
            content_str = str(event.content)
            if "Validated" in content_str:
                validation_success = True
                break
        
        if not validation_success:
            raise CriticalError("Parameter validation failed")
        
        print_result("Parameter validation successful")
        
    except Exception as e:
        print_result(f"Parameter validation failed: {e}", False)
        raise

@measure_time
async def test_fast_integration(ensure_tools_loaded):
    """Test 7: Complex integration."""
    print_test("Complex integration")
    
    try:
        agent = Agent(
            name="FastIntegrationAgent",
            description="Fast agent for integration testing",
            enable_planning=True,
            llm_config={"max_tokens": FAST_CONFIG["max_tokens"], "temperature": FAST_CONFIG["temperature"]}
        )
        
        # Manually register planning tool if needed
        from framework.registry import global_tool_registry
        all_tools = global_tool_registry.list_all_tools()
        planning_tool = next((tool for tool in all_tools if tool.name == "planning"), None)
        
        if planning_tool and not agent.tool_manager.has_tool_id(planning_tool.id):
            agent.tool_manager.register_tool(planning_tool)
        
        # Create unique tool instances
        import uuid
        import copy
        
        calc_tool = copy.deepcopy(fast_calculator._tool)
        calc_tool._id = str(uuid.uuid4())
        calc_tool.name = f"fast_integration_calculator_{id(agent)}"
        
        analyzer_tool = copy.deepcopy(fast_analyzer._tool)
        analyzer_tool._id = str(uuid.uuid4())
        analyzer_tool.name = f"fast_integration_analyzer_{id(agent)}"
        
        agent.register_tool(calc_tool)
        agent.register_tool(analyzer_tool)
        agent.register_sub_agent(FastHelperSubAgent())
        
        events = await collect_events_fast(agent.run(
            input="Calculate 5 + 3, then analyze the result",
            stream=False,
            verbose=True
        ))
        
        if not validator.validate_events(events, "integration"):
            raise CriticalError("Event validation failed")
        
        # Check for multiple tool usage
        tools_used = 0
        for event in events:
            content_str = str(event.content)
            if "fast_calculator" in content_str:
                tools_used += 1
            elif "fast_analyzer" in content_str:
                tools_used += 1
        
        if tools_used == 0:
            raise CriticalError("No tools were used in integration test")
        
        print_result("Integration successful")
        
    except Exception as e:
        print_result(f"Integration failed: {e}", False)
        raise

@measure_time
async def test_fast_performance():
    """Test 8: Performance validation."""
    print_test("Performance validation")
    
    try:
        agent = Agent(
            name="FastPerformanceAgent",
            description="Fast agent for performance testing",
            llm_config={"max_tokens": FAST_CONFIG["max_tokens"], "temperature": FAST_CONFIG["temperature"]}
        )
        
        start_time = time.time()
        
        events = await collect_events_fast(agent.run(
            input="What is 2+2?",
            stream=False,
            verbose=False
        ))
        
        duration = time.time() - start_time
        
        if not validator.validate_events(events, "performance"):
            raise CriticalError("Event validation failed")
        
        if duration > 30:  # Should complete within 30 seconds
            raise CriticalError(f"Performance too slow: {duration:.1f}s")
        
        print_result(f"Performance successful: {duration:.1f}s")
        
    except Exception as e:
        print_result(f"Performance failed: {e}", False)
        raise

# ========================================
# MAIN EXECUTION
# ========================================

async def main():
    """Run the fast real OpenAI integration tests."""
    print_section("FAST REAL OPENAI INTEGRATION TESTS")
    
    # Check for OpenAI API key
    if not os.getenv("OPENAI_API_KEY"):
        print("❌ OPENAI_API_KEY not found in environment variables")
        print("   Please set your OpenAI API key to run real integration tests")
        return False
    
    total_start_time = time.time()
    
    # Core tests in order of importance
    test_functions = [
        ("Basic conversation handling", test_fast_basic_conversation),
        ("Tool calling functionality", test_fast_tool_calling),
        ("Streaming functionality", test_fast_streaming),
        ("Error handling", test_fast_error_handling),
        ("Agent capabilities", test_fast_capabilities),
        ("Parameter validation", test_fast_parameter_validation),
        ("Complex integration", test_fast_integration),
        ("Performance validation", test_fast_performance),
    ]
    
    passed_tests = []
    failed_tests = []
    
    # Run each test
    for test_name, test_func in test_functions:
        try:
            print(f"\n🚀 Running: {test_name}")
            await test_func()
            passed_tests.append(test_name)
            print(f"✅ {test_name} - PASSED")
        except Exception as e:
            failed_tests.append((test_name, str(e)))
            print(f"❌ {test_name} - FAILED: {e}")
            
            # Stop on critical errors
            if isinstance(e, CriticalError):
                print(f"🔴 Critical error detected - stopping test execution")
                break
    
    # Summary
    total_duration = time.time() - total_start_time
    
    print_section("FAST TEST SUMMARY")
    
    print(f"📊 Results:")
    print(f"   Total Tests: {len(test_functions)}")
    print(f"   Passed: {len(passed_tests)}")
    print(f"   Failed: {len(failed_tests)}")
    print(f"   Success Rate: {len(passed_tests)/len(test_functions)*100:.1f}%")
    print(f"   Total Time: {total_duration:.1f}s")
    
    # Show critical errors
    if validator.has_critical_errors():
        print(f"\n🔴 CRITICAL ERRORS DETECTED:")
        print(validator.get_error_summary())
        return False
    
    if failed_tests:
        print(f"\n❌ FAILED TESTS:")
        for test_name, error in failed_tests:
            print(f"   • {test_name}: {error}")
        return False
    else:
        print(f"\n🎉 ALL FAST TESTS PASSED!")
        print(f"   AgentFlow with Real OpenAI is working correctly")
        print(f"   Core functionality validated in {total_duration:.1f}s")
        return True

def cleanup_test_environment():
    """Clean up test environment to prevent interference with other tests."""
    try:
        # Clear services
        from framework.services import ServiceRegistry
        ServiceRegistry.clear()
        
        # Clear agent registry
        from main import agent_registry
        agent_registry.clear()
        
        print("🧹 Test environment cleaned up successfully")
        
    except Exception as e:
        print(f"⚠️  Warning during cleanup: {e}")

if __name__ == "__main__":
    try:
        success = asyncio.run(main())
    finally:
        # Always clean up, even if tests fail
        cleanup_test_environment()
    exit(0 if success else 1) 