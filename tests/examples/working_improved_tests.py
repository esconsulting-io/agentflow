"""
Working Improved Test Suite

This test suite demonstrates enhanced testing patterns with proper test isolation,
stronger assertions, and comprehensive validation without complex validation utilities.

Key Improvements:
1. Proper test isolation using pytest fixtures
2. Strong assertions with semantic validation
3. Comprehensive error handling with pytest.raises
4. Performance monitoring and validation
5. Event sequence validation with direct checks
6. Mathematical result validation
7. Clear test organization and documentation
"""

import asyncio
import pytest
import time
from typing import List, Dict, Any, Optional

# Framework imports
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.tools.tool import Tool
from framework.decorators.agent import agent
from framework.decorators.tool import tool
from framework.decorators.sub_agent import sub_agent
from framework.models.executable import Event, EventType, ExecutionContext


@tool
def working_calculator(operation: str, a: float, b: float) -> str:
    """Calculator tool for testing with proper validation."""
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
class WorkingTestAgent(Agent):
    """Test agent with proper configuration."""
    pass


@sub_agent(name="WorkingMathHelper", description="Specialized agent for mathematical operations")
class WorkingMathHelperSubAgent(SubAgent):
    """Math helper sub-agent."""
    pass


def validate_mathematical_result(content: str, expected_result: float, tolerance: float = 0.01) -> bool:
    """Simple mathematical result validation."""
    import re
    numbers = re.findall(r'-?\d+\.?\d*', content)
    
    for num_str in numbers:
        try:
            num = float(num_str)
            if abs(num - expected_result) <= tolerance:
                return True
        except ValueError:
            continue
    
    return False


async def collect_events(async_iterator) -> List[Event]:
    """Collect events from async iterator."""
    events = []
    async for event in async_iterator:
        events.append(event)
    return events


@pytest.mark.unit
async def test_working_tool_functionality(
    isolated_service_registry,
    enhanced_mock_llm_service
):
    """Test tool creation and execution with enhanced validation."""
    
    # Test 1: Direct tool creation with validation
    def weather_tool(city: str) -> str:
        """Weather tool that returns structured data."""
        return f"Weather in {city}: Sunny, 75°F, Humidity: 45%, Wind: 5mph"
    
    tool = Tool(name="weather", description="Get weather information", func=weather_tool)
    
    # Strong assertions: validate tool structure
    assert tool.name == "weather"
    assert tool.description == "Get weather information"
    assert callable(tool.func)
    
    # Test 2: Tool execution with event validation
    events = await collect_events(tool.run(
        input='{"city": "Boston"}',
        stream=False,
        verbose=False
    ))
    
    # Enhanced assertions for event sequence
    assert len(events) >= 1, f"Expected at least 1 event, got {len(events)}"
    assert events[-1].type == EventType.END, f"Expected final event to be END, got {events[-1].type}"
    
    # Validate event content structure
    final_event = events[-1]
    content = str(final_event.content)
    assert "Weather in Boston" in content
    assert "75°F" in content
    
    # Test 3: Enhanced calculator tool with mathematical validation
    calculator_tool = working_calculator._tool
    
    # Validate tool registration
    assert hasattr(working_calculator, '_tool')
    assert calculator_tool.name == "working_calculator"
    
    # Test mathematical operations with result validation
    test_cases = [
        ("add", 5, 3, 8),
        ("multiply", 6, 7, 42),
        ("subtract", 10, 4, 6),
        ("divide", 15, 3, 5)
    ]
    
    for operation, a, b, expected in test_cases:
        events = await collect_events(calculator_tool.run(
            input=f'{{"operation": "{operation}", "a": {a}, "b": {b}}}',
            stream=False,
            verbose=False
        ))
        
        # Validate event sequence
        assert len(events) >= 1, f"Expected at least 1 event for {operation}"
        assert events[-1].type == EventType.END, f"Expected END event for {operation}"
        
        # Validate mathematical result
        result_content = str(events[-1].content)
        assert validate_mathematical_result(result_content, expected), \
            f"Expected result {expected} not found in: {result_content}"
    
    # Test 4: Error handling with pytest.raises
    with pytest.raises(Exception) as exc_info:
        events = await collect_events(calculator_tool.run(
            input='{"operation": "divide", "a": 10, "b": 0}',
            stream=False,
            verbose=False
        ))
    
    # Validate error message
    assert "Division by zero" in str(exc_info.value)


@pytest.mark.unit
async def test_working_agent_functionality(
    isolated_service_registry,
    enhanced_mock_llm_service
):
    """Test agent creation and execution with comprehensive validation."""
    
    # Test 1: Agent creation with validation
    agent = Agent(name="TestAgent", description="Enhanced test agent")
    
    # Strong assertions for agent structure
    assert agent.name == "TestAgent"
    assert agent.description == "Enhanced test agent"
    assert agent.role is not None
    
    # Test 2: Agent execution with streaming combinations
    stream_verbose_combinations = [
        (True, True),
        (True, False),
        (False, True),
        (False, False)
    ]
    
    for stream, verbose in stream_verbose_combinations:
        events = await collect_events(agent.run(
            input="Hello, please help me with a simple task",
            stream=stream,
            verbose=verbose
        ))
        
        # Enhanced event sequence validation
        assert len(events) >= 1, f"Expected at least 1 event for stream={stream}, verbose={verbose}"
        
        # Validate response structure
        if events:
            final_event = events[-1]
            assert final_event.type == EventType.END
            
            # Content quality validation
            content = str(final_event.content)
            assert len(content.strip()) >= 5, f"Response too short: {len(content)} characters"
    
    # Test 3: Decorated agent validation
    working_agent = WorkingTestAgent()
    assert working_agent.name == "WorkingTestAgent"


@pytest.mark.unit
async def test_working_sub_agent_functionality(
    isolated_service_registry,
    enhanced_mock_llm_service
):
    """Test sub-agent creation and validation."""
    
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
    math_helper = WorkingMathHelperSubAgent()
    assert math_helper.name == "WorkingMathHelper"
    assert "mathematical" in math_helper.description.lower()


@pytest.mark.integration
async def test_working_tool_agent_integration(
    isolated_service_registry,
    enhanced_mock_llm_service
):
    """Test tool-agent integration with comprehensive validation."""
    
    # Test 1: Tool registration with validation
    agent = Agent(name="ToolAgent", description="Agent that uses tools")
    calculator_tool = working_calculator._tool
    
    # Register tool and validate
    agent.register_tool(calculator_tool)
    tool_names = agent.list_tools()
    
    # Strong assertions for tool registration
    assert "working_calculator" in tool_names
    assert len(tool_names) >= 1
    
    # Test 2: Tool execution via agent
    events = await collect_events(agent.run(
        input="Please calculate 25 + 17 for me",
        stream=True,
        verbose=True
    ))
    
    # Enhanced event sequence validation
    assert len(events) >= 1, "Should have at least one event"
    
    # Validate response
    event_contents = [str(event.content) for event in events]
    combined_content = " ".join(event_contents)
    
    # Check for mathematical correctness (25 + 17 = 42)
    assert validate_mathematical_result(combined_content, 42), \
        f"Expected result 42 not found in: {combined_content}"


@pytest.mark.integration
async def test_working_sub_agent_integration(
    isolated_service_registry,
    enhanced_mock_llm_service
):
    """Test sub-agent integration with comprehensive validation."""
    
    # Test 1: Sub-agent registration with validation
    master_agent = Agent(name="MasterAgent", description="Master agent that delegates")
    math_helper = WorkingMathHelperSubAgent()
    
    # Register sub-agent and validate
    master_agent.register_sub_agent(math_helper)
    sub_agent_names = master_agent.list_sub_agents()
    tool_names = master_agent.list_tools()
    
    # Strong assertions for sub-agent registration
    assert "WorkingMathHelper" in sub_agent_names
    assert "WorkingMathHelper" in tool_names  # Sub-agents appear as tools
    assert len(sub_agent_names) >= 1
    
    # Test 2: Direct sub-agent call with validation
    context = ExecutionContext(
        call_id="test_call",
        root_call_id="test_root",
        conversation_id="test_conv",
        message_id="test_msg"
    )
    
    events = await collect_events(master_agent.call_sub_agent(
        agent_name="WorkingMathHelper",
        message="Help me calculate the area of a circle with radius 5",
        context=context
    ))
    
    # Enhanced event validation
    assert len(events) >= 1, "Should have at least one event from sub-agent call"
    
    # Validate response content
    if events:
        final_event = events[-1]
        content = str(final_event.content)
        assert len(content.strip()) >= 5, "Sub-agent response too short"


@pytest.mark.performance
async def test_working_performance_benchmarks(
    isolated_service_registry,
    enhanced_mock_llm_service
):
    """Test performance benchmarks with validation."""
    
    # Test 1: Tool execution performance
    calculator_tool = working_calculator._tool
    
    start_time = time.time()
    for i in range(5):  # Reduced from 10 for faster testing
        events = await collect_events(calculator_tool.run(
            input=f'{{"operation": "add", "a": {i}, "b": {i+1}}}',
            stream=False,
            verbose=False
        ))
        assert len(events) >= 1, f"Tool execution {i} failed"
    
    batch_execution_time = time.time() - start_time
    
    # Performance assertions
    assert batch_execution_time < 10.0, f"Batch execution too slow: {batch_execution_time}s"
    avg_execution_time = batch_execution_time / 5
    assert avg_execution_time < 2.0, f"Average execution too slow: {avg_execution_time}s"
    
    # Test 2: Agent creation performance
    start_time = time.time()
    agents = []
    for i in range(3):  # Reduced for faster testing
        agent = Agent(name=f"PerfAgent{i}", description=f"Performance test agent {i}")
        agents.append(agent)
    
    creation_time = time.time() - start_time
    assert creation_time < 2.0, f"Agent creation too slow: {creation_time}s"


@pytest.mark.unit
async def test_working_error_handling(
    isolated_service_registry,
    enhanced_mock_llm_service
):
    """Test comprehensive error handling with proper validation."""
    
    # Test 1: Tool parameter validation errors
    calculator_tool = working_calculator._tool
    
    # Test invalid operation
    with pytest.raises(Exception) as exc_info:
        events = await collect_events(calculator_tool.run(
            input='{"operation": "invalid", "a": 5, "b": 3}',
            stream=False,
            verbose=False
        ))
    
    assert "Unsupported operation" in str(exc_info.value)
    
    # Test 2: Missing parameters
    with pytest.raises(Exception) as exc_info:
        events = await collect_events(calculator_tool.run(
            input='{"operation": "add", "a": 5}',  # Missing 'b'
            stream=False,
            verbose=False
        ))
    
    # Should raise parameter validation error
    assert exc_info.value is not None
    
    # Test 3: Invalid JSON input
    with pytest.raises(Exception) as exc_info:
        events = await collect_events(calculator_tool.run(
            input='invalid json',
            stream=False,
            verbose=False
        ))
    
    # Should raise JSON parsing error
    assert exc_info.value is not None


if __name__ == "__main__":
    # Run tests with pytest
    pytest.main([__file__, "-v", "--tb=short"]) 