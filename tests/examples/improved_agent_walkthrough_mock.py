"""
Improved Agent Framework - Mock Test Suite

This test suite demonstrates enhanced validation, proper test isolation, and stronger assertions
for the agentic framework using mock services. It addresses the critical issues identified in
the code review and follows production-grade testing best practices.

Key Improvements:
1. Enhanced assertions with semantic validation
2. Proper test isolation using pytest fixtures
3. Comprehensive error handling with pytest.raises
4. Performance monitoring and validation
5. Event sequence validation with strong checks
6. Mathematical result validation with tolerance
7. Structured test organization with clear documentation
8. Elimination of print-based debugging in favor of proper assertions

Architecture:
- Uses pytest fixtures for proper test isolation
- Implements enhanced validation utilities
- Follows fail-fast principles with strong assertions
- Provides comprehensive error detection and reporting
"""

import asyncio
import pytest
from typing import List, Dict, Any, Optional
import time

# Framework imports
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.tools.tool import Tool
from framework.decorators.agent import agent
from framework.decorators.tool import tool
from framework.decorators.sub_agent import sub_agent
from framework.models.executable import Event, EventType, ExecutionContext

# Enhanced test utilities
from tests.utils.enhanced_test_validators import (
    assert_valid_agent_response,
    assert_mathematical_result,
    assert_valid_event_sequence,
    assert_performance_acceptable,
    TestAssertionHelper
)


@tool
def enhanced_calculator(operation: str, a: float, b: float) -> str:
    """Enhanced calculator tool for testing with proper validation."""
    if operation == "add":
        result = a + b
    elif operation == "subtract":
        result = a - b
    elif operation == "multiply":
        result = a * b
    elif operation == "divide":
        if b == 0:
            raise ValueError("Division by zero is not allowed")
        result = a / b
    else:
        raise ValueError(f"Unsupported operation: {operation}")
    
    return f"The result of {a} {operation} {b} is {result}"


@agent
class EnhancedTestAgent(Agent):
    """Enhanced test agent with proper configuration."""
    pass


@sub_agent(name="MathSpecialist", description="Specialized agent for mathematical operations and calculations")
class MathSpecialistSubAgent(SubAgent):
    """Enhanced math specialist sub-agent."""
    pass


@pytest.mark.unit
async def test_enhanced_tool_functionality(
    isolated_service_registry,
    enhanced_mock_llm_service,
    test_assertion_helper,
    performance_monitor,
    event_collector
):
    """Test enhanced tool creation and execution with comprehensive validation."""
    
    # Test 1: Direct tool creation with validation
    def weather_tool(city: str) -> str:
        """Weather tool that returns structured data."""
        return f"Weather in {city}: Sunny, 75°F, Humidity: 45%, Wind: 5mph"
    
    tool = Tool(name="weather", description="Get weather information", func=weather_tool)
    
    # Strong assertion: validate tool structure
    assert tool.name == "weather"
    assert tool.description == "Get weather information"
    assert callable(tool.func)
    
    # Test 2: Tool execution with event validation
    events = await event_collector.collect_events(tool.run(
        input='{"city": "Boston"}',
        stream=False,
        verbose=False
    ))
    
    # Enhanced assertions for event sequence
    assert_valid_event_sequence(
        events,
        expected_types=[EventType.END.value],
        min_events=1,
        stream_enabled=False
    )
    
    # Validate event content structure
    final_event = events[-1]
    assert final_event.type == EventType.END
    assert "Weather in Boston" in str(final_event.content)
    assert "75°F" in str(final_event.content)
    
    # Test 3: Enhanced calculator tool with mathematical validation
    calculator_tool = enhanced_calculator._tool
    
    # Validate tool registration
    assert hasattr(enhanced_calculator, '_tool')
    assert calculator_tool.name == "enhanced_calculator"
    
    # Test mathematical operations with result validation
    test_cases = [
        ("add", 5, 3, 8),
        ("multiply", 6, 7, 42),
        ("subtract", 10, 4, 6),
        ("divide", 15, 3, 5)
    ]
    
    for operation, a, b, expected in test_cases:
        events = await event_collector.collect_events(calculator_tool.run(
            input=f'{{"operation": "{operation}", "a": {a}, "b": {b}}}',
            stream=False,
            verbose=False
        ))
        
        # Validate event sequence
        assert_valid_event_sequence(events, min_events=1, stream_enabled=False)
        
        # Validate mathematical result
        result_content = str(events[-1].content)
        assert_mathematical_result(result_content, expected, tolerance=0.01)
    
    # Test 4: Error handling with pytest.raises
    with pytest.raises(Exception) as exc_info:
        await event_collector.collect_events(calculator_tool.run(
            input='{"operation": "divide", "a": 10, "b": 0}',
            stream=False,
            verbose=False
        ))
    
    # Validate error message
    assert "Division by zero" in str(exc_info.value)
    
    # Performance validation
    execution_time = performance_monitor.get_execution_time()
    assert_performance_acceptable(execution_time, max_time=5.0, warn_time=2.0)


@pytest.mark.unit
async def test_enhanced_agent_functionality(
    isolated_service_registry,
    enhanced_mock_llm_service,
    test_assertion_helper,
    performance_monitor,
    event_collector
):
    """Test enhanced agent creation and execution with comprehensive validation."""
    
    # Test 1: Agent creation with validation
    agent = Agent(name="TestAgent", description="Enhanced test agent")
    
    # Strong assertions for agent structure
    assert agent.name == "TestAgent"
    assert agent.description == "Enhanced test agent"
    # Note: max_turns is not a direct attribute but part of config
    
    # Test 2: Agent execution with all streaming combinations
    stream_verbose_combinations = [
        (True, True),
        (True, False),
        (False, True),
        (False, False)
    ]
    
    for stream, verbose in stream_verbose_combinations:
        events = await event_collector.collect_events(agent.run(
            input="Hello, please help me with a simple task",
            stream=stream,
            verbose=verbose
        ))
        
        # Enhanced event sequence validation
        assert_valid_event_sequence(
            events,
            min_events=1,
            stream_enabled=stream
        )
        
        # Validate response structure
        if events:
            final_event = events[-1]
            assert final_event.type == EventType.END
            
            # Content quality validation
            content = str(final_event.content)
            assert len(content.strip()) >= 10, f"Response too short: {len(content)} characters"
            assert "task" in content.lower() or "help" in content.lower(), "Response should acknowledge the request"
    
    # Test 3: Decorated agent validation
    enhanced_agent = EnhancedTestAgent()
    assert enhanced_agent.name == "EnhancedTestAgent"
    
    # Performance validation
    execution_time = performance_monitor.get_execution_time()
    assert_performance_acceptable(execution_time, max_time=10.0, warn_time=5.0)


@pytest.mark.unit
async def test_enhanced_sub_agent_functionality(
    isolated_service_registry,
    enhanced_mock_llm_service,
    test_assertion_helper,
    performance_monitor
):
    """Test enhanced sub-agent creation and validation."""
    
    # Test 1: Sub-agent creation with comprehensive validation
    sub_agent = SubAgent(name="TestSubAgent", description="Enhanced test sub-agent")
    
    # Strong assertions for sub-agent structure
    assert sub_agent.name == "TestSubAgent"
    assert sub_agent.description == "Enhanced test sub-agent"
    assert sub_agent.role is not None
    assert len(sub_agent.role.strip()) > 0
    
    # Test 2: Sub-agent tool schema validation
    tool_schema = sub_agent.tool_schema
    assert tool_schema is not None
    assert hasattr(tool_schema, '__name__')
    assert callable(tool_schema)
    
    # Test 3: Tool definition validation with schema checking
    tool_def = sub_agent.get_tool_definition()
    
    # Validate tool definition structure
    required_fields = ["type", "function"]
    for field in required_fields:
        assert field in tool_def, f"Missing required field: {field}"
    
    function_def = tool_def["function"]
    required_function_fields = ["name", "description", "parameters"]
    for field in required_function_fields:
        assert field in function_def, f"Missing required function field: {field}"
    
    # Validate function name matches sub-agent name
    assert function_def["name"] == sub_agent.name
    
    # Test 4: Decorated sub-agent validation
    math_specialist = MathSpecialistSubAgent()
    assert math_specialist.name == "MathSpecialist"
    assert "mathematical" in math_specialist.description.lower()
    
    # Performance validation
    execution_time = performance_monitor.get_execution_time()
    assert_performance_acceptable(execution_time, max_time=2.0, warn_time=1.0)


@pytest.mark.integration
async def test_enhanced_tool_agent_integration(
    isolated_service_registry,
    enhanced_mock_llm_service,
    test_assertion_helper,
    performance_monitor,
    event_collector
):
    """Test enhanced tool-agent integration with comprehensive validation."""
    
    # Test 1: Tool registration with validation
    agent = Agent(name="ToolAgent", description="Agent that uses tools", max_turns=10)
    calculator_tool = enhanced_calculator._tool
    
    # Register tool and validate
    agent.register_tool(calculator_tool)
    tool_names = agent.list_tools()
    
    # Strong assertions for tool registration
    assert "enhanced_calculator" in tool_names
    assert len(tool_names) >= 1
    
    # Test 2: Tool execution via agent with mathematical validation
    events = await event_collector.collect_events(agent.run(
        input="Please calculate 25 + 17 for me",
        stream=True,
        verbose=True
    ))
    
    # Enhanced event sequence validation
    assert_valid_event_sequence(
        events,
        min_events=2,  # Should have agent response + tool execution
        stream_enabled=True
    )
    
    # Validate tool was called and result is correct
    event_contents = [str(event.content) for event in events]
    combined_content = " ".join(event_contents)
    
    # Check for mathematical correctness
    assert_mathematical_result(combined_content, 42, tolerance=0.01)
    
    # Test 3: Error handling in tool execution
    with pytest.raises(Exception):
        await event_collector.collect_events(agent.run(
            input="Please divide 10 by 0",
            stream=False,
            verbose=False
        ))
    
    # Performance validation
    execution_time = performance_monitor.get_execution_time()
    assert_performance_acceptable(execution_time, max_time=15.0, warn_time=8.0)


@pytest.mark.integration
async def test_enhanced_sub_agent_integration(
    isolated_service_registry,
    enhanced_mock_llm_service,
    test_assertion_helper,
    performance_monitor,
    event_collector
):
    """Test enhanced sub-agent integration with comprehensive validation."""
    
    # Test 1: Sub-agent registration with validation
    master_agent = Agent(name="MasterAgent", description="Master agent that delegates", max_turns=15)
    math_specialist = MathSpecialistSubAgent()
    
    # Register sub-agent and validate
    master_agent.register_sub_agent(math_specialist)
    sub_agent_names = master_agent.list_sub_agents()
    tool_names = master_agent.list_tools()
    
    # Strong assertions for sub-agent registration
    assert "MathSpecialist" in sub_agent_names
    assert "MathSpecialist" in tool_names  # Sub-agents appear as tools
    assert len(sub_agent_names) >= 1
    
    # Test 2: Direct sub-agent call with validation
    context = ExecutionContext(
        call_id="test_call",
        root_call_id="test_root",
        conversation_id="test_conv",
        message_id="test_msg"
    )
    
    events = await event_collector.collect_events(master_agent.call_sub_agent(
        agent_name="MathSpecialist",
        message="Help me calculate the area of a circle with radius 5",
        context=context
    ))
    
    # Enhanced event validation
    assert_valid_event_sequence(events, min_events=1)
    
    # Validate response content
    if events:
        final_event = events[-1]
        content = str(final_event.content)
        assert len(content.strip()) >= 10, "Sub-agent response too short"
        assert any(keyword in content.lower() for keyword in ["area", "circle", "radius"]), \
            "Response should acknowledge the mathematical request"
    
    # Test 3: Sub-agent execution via master agent
    events = await event_collector.collect_events(master_agent.run(
        input="I need help with mathematical calculations involving geometry",
        stream=True,
        verbose=True
    ))
    
    # Enhanced event sequence validation
    assert_valid_event_sequence(
        events,
        min_events=2,  # Should have master agent response + sub-agent delegation
        stream_enabled=True
    )
    
    # Performance validation
    execution_time = performance_monitor.get_execution_time()
    assert_performance_acceptable(execution_time, max_time=20.0, warn_time=10.0)


@pytest.mark.performance
async def test_performance_benchmarks(
    isolated_service_registry,
    enhanced_mock_llm_service,
    performance_monitor
):
    """Test performance benchmarks with strict validation."""
    
    # Test 1: Tool execution performance
    calculator_tool = enhanced_calculator._tool
    
    start_time = time.time()
    for i in range(10):
        events = []
        async for event in calculator_tool.run(
            input=f'{{"operation": "add", "a": {i}, "b": {i+1}}}',
            stream=False,
            verbose=False
        ):
            events.append(event)
    
    batch_execution_time = time.time() - start_time
    
    # Performance assertions
    assert batch_execution_time < 5.0, f"Batch execution too slow: {batch_execution_time}s"
    avg_execution_time = batch_execution_time / 10
    assert avg_execution_time < 0.5, f"Average execution too slow: {avg_execution_time}s"
    
    # Test 2: Agent creation performance
    start_time = time.time()
    agents = []
    for i in range(5):
        agent = Agent(name=f"PerfAgent{i}", description=f"Performance test agent {i}")
        agents.append(agent)
    
    creation_time = time.time() - start_time
    assert creation_time < 1.0, f"Agent creation too slow: {creation_time}s"
    
    # Overall performance validation
    total_execution_time = performance_monitor.get_execution_time()
    assert_performance_acceptable(total_execution_time, max_time=10.0, warn_time=5.0)


@pytest.mark.unit
async def test_error_handling_comprehensive(
    isolated_service_registry,
    enhanced_mock_llm_service,
    error_tracker
):
    """Test comprehensive error handling with proper validation."""
    
    # Test 1: Tool parameter validation errors
    calculator_tool = enhanced_calculator._tool
    
    # Test invalid operation
    with pytest.raises(Exception) as exc_info:
        events = []
        async for event in calculator_tool.run(
            input='{"operation": "invalid", "a": 5, "b": 3}',
            stream=False,
            verbose=False
        ):
            events.append(event)
    
    assert "Unsupported operation" in str(exc_info.value)
    
    # Test 2: Missing parameters
    with pytest.raises(Exception) as exc_info:
        events = []
        async for event in calculator_tool.run(
            input='{"operation": "add", "a": 5}',  # Missing 'b'
            stream=False,
            verbose=False
        ):
            events.append(event)
    
    # Should raise parameter validation error
    assert exc_info.value is not None
    
    # Test 3: Invalid JSON input
    with pytest.raises(Exception) as exc_info:
        events = []
        async for event in calculator_tool.run(
            input='invalid json',
            stream=False,
            verbose=False
        ):
            events.append(event)
    
    # Should raise JSON parsing error
    assert exc_info.value is not None
    
    # Validate error tracking
    error_tracker.assert_expected_errors(0)  # No unexpected errors should be tracked


if __name__ == "__main__":
    # Run tests with pytest
    pytest.main([__file__, "-v", "--tb=short"]) 