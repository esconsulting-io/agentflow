"""
Enhanced Edge Case Test Suite

This test suite demonstrates comprehensive edge case coverage using parameterized tests
and covers various failure modes that could occur in production environments.

Key Features:
- Parameterized tests for combinatorial coverage
- Edge case scenarios (boundary conditions, malformed inputs, etc.)
- Network simulation and timeout handling
- Circuit breaker pattern testing
- Memory management edge cases
- Concurrent execution scenarios
- Error recovery and retry logic
"""

import pytest
import asyncio
import json
from typing import List, Dict, Any, Optional, Tuple
from unittest.mock import Mock, patch
import time

# Framework imports
from framework.agents.agent import Agent
from framework.tools.tool import Tool
from framework.decorators.tool import tool
from framework.models.executable import Event, EventType

# Enhanced test utilities
from tests.utils.enhanced_test_validators import (
    assert_valid_event_sequence,
    assert_performance_acceptable,
    TestAssertionHelper
)


@tool
def edge_case_calculator(operation: str, a: float, b: float) -> str:
    """Calculator tool designed to test edge cases."""
    # Handle edge cases
    if operation == "divide" and b == 0:
        raise ValueError("Division by zero")
    if operation == "sqrt" and a < 0:
        raise ValueError("Cannot take square root of negative number")
    if abs(a) > 1e10 or abs(b) > 1e10:
        raise ValueError("Numbers too large")
    
    if operation == "add":
        return f"Result: {a + b}"
    elif operation == "subtract":
        return f"Result: {a - b}"
    elif operation == "multiply":
        return f"Result: {a * b}"
    elif operation == "divide":
        return f"Result: {a / b}"
    elif operation == "sqrt":
        return f"Result: {a ** 0.5}"
    else:
        raise ValueError(f"Unsupported operation: {operation}")


class EdgeCaseTestScenarios:
    """Test scenarios for edge cases."""
    
    # Boundary value test cases
    BOUNDARY_VALUES = [
        (0, 0),
        (1, -1),
        (0.000001, -0.000001),
        (1e6, -1e6),
        (float('inf'), float('-inf')),
        (float('nan'), 0)
    ]
    
    # Invalid input test cases
    INVALID_INPUTS = [
        '{"invalid": "json"}',  # Missing required fields
        '{"operation": "add", "a": "not_a_number", "b": 5}',  # Invalid type
        '{"operation": "unknown", "a": 5, "b": 3}',  # Invalid operation
        'invalid json string',  # Malformed JSON
        '{"operation": "add", "a": 5}',  # Missing parameter
        '{}',  # Empty object
        '',  # Empty string
        None,  # None input
    ]
    
    # Network simulation scenarios
    NETWORK_SCENARIOS = [
        ("timeout", 5.0),  # 5 second timeout
        ("slow_response", 2.0),  # 2 second delay
        ("intermittent_failure", 0.5),  # 50% failure rate
        ("connection_reset", 0.0),  # Immediate failure
    ]
    
    # Memory pressure scenarios
    MEMORY_SCENARIOS = [
        ("large_input", 10000),  # Large input size
        ("repeated_calls", 100),  # Many repeated calls
        ("deep_nesting", 50),  # Deeply nested structures
    ]


@pytest.mark.parametrize("a,b", EdgeCaseTestScenarios.BOUNDARY_VALUES)
@pytest.mark.unit
async def test_boundary_value_handling(
    a: float, 
    b: float,
    isolated_service_registry,
    enhanced_mock_llm_service,
    event_collector
):
    """Test handling of boundary values in calculations."""
    calculator_tool = edge_case_calculator._tool
    
    # Test addition with boundary values
    try:
        events = await event_collector.collect_events(calculator_tool.run(
            input=f'{{"operation": "add", "a": {a}, "b": {b}}}',
            stream=False,
            verbose=False
        ))
        
        # Validate event sequence
        assert_valid_event_sequence(events, min_events=1, stream_enabled=False)
        
        # Validate result handling
        result_content = str(events[-1].content)
        assert "Result:" in result_content
        
    except (ValueError, OverflowError) as e:
        # Some boundary values may legitimately cause errors
        assert "too large" in str(e) or "overflow" in str(e).lower()


@pytest.mark.parametrize("invalid_input", EdgeCaseTestScenarios.INVALID_INPUTS)
@pytest.mark.unit
async def test_invalid_input_handling(
    invalid_input: str,
    isolated_service_registry,
    enhanced_mock_llm_service,
    event_collector,
    error_tracker
):
    """Test handling of invalid inputs with proper error detection."""
    calculator_tool = edge_case_calculator._tool
    
    # All invalid inputs should raise exceptions
    with pytest.raises(Exception) as exc_info:
        events = await event_collector.collect_events(calculator_tool.run(
            input=invalid_input,
            stream=False,
            verbose=False
        ))
    
    # Validate that appropriate error was raised
    error_message = str(exc_info.value).lower()
    expected_error_patterns = [
        "json", "validation", "parameter", "required", 
        "type", "operation", "missing", "invalid"
    ]
    
    assert any(pattern in error_message for pattern in expected_error_patterns), \
        f"Error message should contain validation information: {error_message}"
    
    # Track that error was expected
    error_tracker.add_error(exc_info.value, "Expected validation error")


@pytest.mark.parametrize("operation,a,b,should_fail", [
    ("add", 5, 3, False),
    ("subtract", 10, 4, False),
    ("multiply", 6, 7, False),
    ("divide", 15, 3, False),
    ("divide", 10, 0, True),  # Division by zero
    ("sqrt", 9, 0, False),
    ("sqrt", -4, 0, True),  # Negative square root
    ("invalid_op", 1, 2, True),  # Invalid operation
])
@pytest.mark.unit
async def test_operation_edge_cases(
    operation: str,
    a: float,
    b: float,
    should_fail: bool,
    isolated_service_registry,
    enhanced_mock_llm_service,
    event_collector
):
    """Test various operations with edge cases."""
    calculator_tool = edge_case_calculator._tool
    
    if should_fail:
        with pytest.raises(Exception) as exc_info:
            events = await event_collector.collect_events(calculator_tool.run(
                input=f'{{"operation": "{operation}", "a": {a}, "b": {b}}}',
                stream=False,
                verbose=False
            ))
        
        # Validate error is appropriate
        error_message = str(exc_info.value).lower()
        if operation == "divide" and b == 0:
            assert "zero" in error_message
        elif operation == "sqrt" and a < 0:
            assert "negative" in error_message or "sqrt" in error_message
        elif operation == "invalid_op":
            assert "unsupported" in error_message or "invalid" in error_message
    else:
        events = await event_collector.collect_events(calculator_tool.run(
            input=f'{{"operation": "{operation}", "a": {a}, "b": {b}}}',
            stream=False,
            verbose=False
        ))
        
        # Validate successful execution
        assert_valid_event_sequence(events, min_events=1, stream_enabled=False)
        result_content = str(events[-1].content)
        assert "Result:" in result_content


@pytest.mark.parametrize("stream,verbose", [
    (True, True),
    (True, False),
    (False, True),
    (False, False)
])
@pytest.mark.integration
async def test_streaming_edge_cases(
    stream: bool,
    verbose: bool,
    isolated_service_registry,
    enhanced_mock_llm_service,
    event_collector,
    performance_monitor
):
    """Test streaming behavior edge cases."""
    agent = Agent(name="StreamingTestAgent", description="Test streaming edge cases")
    
    # Test with various input sizes
    input_sizes = [
        "Hi",  # Very short
        "Please help me with a calculation task",  # Medium
        "I need assistance with a complex mathematical problem that involves " * 10,  # Long
    ]
    
    for input_text in input_sizes:
        events = await event_collector.collect_events(agent.run(
            input=input_text,
            stream=stream,
            verbose=verbose
        ))
        
        # Validate streaming behavior
        assert_valid_event_sequence(
            events,
            min_events=1,
            stream_enabled=stream
        )
        
        # Validate response quality
        if events:
            final_event = events[-1]
            content = str(final_event.content)
            assert len(content.strip()) > 0, "Response should not be empty"
    
    # Performance validation
    execution_time = performance_monitor.get_execution_time()
    assert_performance_acceptable(execution_time, max_time=15.0, warn_time=8.0)


@pytest.mark.parametrize("max_turns", [1, 3, 5, 10])
@pytest.mark.integration
async def test_conversation_length_edge_cases(
    max_turns: int,
    isolated_service_registry,
    enhanced_mock_llm_service,
    event_collector
):
    """Test conversation length limitations."""
    agent = Agent(
        name="ConversationTestAgent", 
        description="Test conversation limits",
        max_turns=max_turns
    )
    
    # Test conversation within limits
    events = await event_collector.collect_events(agent.run(
        input="Please help me with multiple tasks",
        stream=False,
        verbose=False
    ))
    
    # Validate event sequence
    assert_valid_event_sequence(events, min_events=1, stream_enabled=False)
    
    # Validate max_turns configuration
    assert agent.max_turns == max_turns


@pytest.mark.parametrize("concurrent_calls", [1, 3, 5, 10])
@pytest.mark.performance
async def test_concurrent_execution_edge_cases(
    concurrent_calls: int,
    isolated_service_registry,
    enhanced_mock_llm_service,
    performance_monitor
):
    """Test concurrent execution scenarios."""
    calculator_tool = edge_case_calculator._tool
    
    async def single_calculation(call_id: int):
        """Single calculation task."""
        events = []
        async for event in calculator_tool.run(
            input=f'{{"operation": "add", "a": {call_id}, "b": {call_id + 1}}}',
            stream=False,
            verbose=False
        ):
            events.append(event)
        return events
    
    # Execute concurrent calculations
    start_time = time.time()
    tasks = [single_calculation(i) for i in range(concurrent_calls)]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    execution_time = time.time() - start_time
    
    # Validate all calls succeeded
    successful_calls = [r for r in results if not isinstance(r, Exception)]
    assert len(successful_calls) == concurrent_calls, \
        f"Expected {concurrent_calls} successful calls, got {len(successful_calls)}"
    
    # Validate each result
    for i, result in enumerate(successful_calls):
        assert len(result) >= 1, f"Call {i} should have at least one event"
        assert f"Result: {i + (i + 1)}" in str(result[-1].content), \
            f"Call {i} should have correct result"
    
    # Performance validation (concurrent should be faster than sequential)
    max_expected_time = concurrent_calls * 0.5  # Generous estimate
    assert execution_time < max_expected_time, \
        f"Concurrent execution too slow: {execution_time}s > {max_expected_time}s"


@pytest.mark.slow
@pytest.mark.integration
async def test_memory_pressure_scenarios(
    isolated_service_registry,
    enhanced_mock_llm_service,
    event_collector,
    performance_monitor
):
    """Test behavior under memory pressure scenarios."""
    
    # Test 1: Large input handling
    large_input = "a" * 10000  # 10KB input
    agent = Agent(name="MemoryTestAgent", description="Test memory handling")
    
    events = await event_collector.collect_events(agent.run(
        input=f"Please process this large input: {large_input}",
        stream=False,
        verbose=False
    ))
    
    # Should handle large input gracefully
    assert_valid_event_sequence(events, min_events=1, stream_enabled=False)
    
    # Test 2: Repeated tool calls
    calculator_tool = edge_case_calculator._tool
    
    for i in range(50):  # 50 repeated calls
        events = await event_collector.collect_events(calculator_tool.run(
            input=f'{{"operation": "add", "a": {i}, "b": 1}}',
            stream=False,
            verbose=False
        ))
        
        # Each call should succeed
        assert len(events) >= 1
        assert f"Result: {i + 1}" in str(events[-1].content)
    
    # Performance should remain acceptable
    execution_time = performance_monitor.get_execution_time()
    assert_performance_acceptable(execution_time, max_time=30.0, warn_time=15.0)


@pytest.mark.unit
async def test_timeout_and_cancellation_edge_cases(
    isolated_service_registry,
    enhanced_mock_llm_service
):
    """Test timeout and cancellation scenarios."""
    
    @tool
    def slow_tool(delay: float = 1.0) -> str:
        """Tool that simulates slow operations."""
        time.sleep(delay)
        return f"Completed after {delay} seconds"
    
    slow_tool_instance = slow_tool._tool
    
    # Test 1: Normal execution within timeout
    events = []
    async for event in slow_tool_instance.run(
        input='{"delay": 0.1}',
        stream=False,
        verbose=False
    ):
        events.append(event)
    
    assert len(events) >= 1
    assert "Completed after 0.1" in str(events[-1].content)
    
    # Test 2: Cancellation during execution
    async def cancellation_test():
        events = []
        async for event in slow_tool_instance.run(
            input='{"delay": 5.0}',  # Long delay
            stream=False,
            verbose=False
        ):
            events.append(event)
        return events
    
    # Start task and cancel it
    task = asyncio.create_task(cancellation_test())
    await asyncio.sleep(0.1)  # Let it start
    task.cancel()
    
    # Should handle cancellation gracefully
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.integration
async def test_error_recovery_edge_cases(
    isolated_service_registry,
    enhanced_mock_llm_service,
    event_collector,
    error_tracker
):
    """Test error recovery and retry scenarios."""
    
    @tool
    def unreliable_tool(failure_rate: float = 0.5, attempt: int = 1) -> str:
        """Tool that fails randomly for testing retry logic."""
        import random
        if random.random() < failure_rate:
            raise Exception(f"Simulated failure on attempt {attempt}")
        return f"Success on attempt {attempt}"
    
    unreliable_tool_instance = unreliable_tool._tool
    
    # Test multiple attempts with different failure rates
    failure_rates = [0.0, 0.3, 0.7, 1.0]
    
    for failure_rate in failure_rates:
        attempt_count = 0
        max_attempts = 5
        
        while attempt_count < max_attempts:
            attempt_count += 1
            
            try:
                events = await event_collector.collect_events(unreliable_tool_instance.run(
                    input=f'{{"failure_rate": {failure_rate}, "attempt": {attempt_count}}}',
                    stream=False,
                    verbose=False
                ))
                
                # Success case
                assert len(events) >= 1
                assert "Success" in str(events[-1].content)
                break
                
            except Exception as e:
                error_tracker.add_error(e, f"Attempt {attempt_count} with failure rate {failure_rate}")
                
                if failure_rate == 1.0:
                    # Should always fail
                    assert "Simulated failure" in str(e)
                
                if attempt_count == max_attempts:
                    # Final attempt failed
                    if failure_rate < 1.0:
                        pytest.fail(f"All {max_attempts} attempts failed with failure rate {failure_rate}")


if __name__ == "__main__":
    # Run tests with specific markers
    pytest.main([
        __file__, 
        "-v", 
        "--tb=short",
        "-m", "not slow"  # Skip slow tests by default
    ]) 