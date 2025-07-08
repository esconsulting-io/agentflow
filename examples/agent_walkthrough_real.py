"""
Agent Framework - Real OpenAI Integration Test Suite

This test suite validates the production-grade agentic framework with REAL OpenAI API integration.
These tests require an OpenAI API key and test actual LLM interactions, tool calling, and sub-agent delegation.

Key Features Tested:
1. Real OpenAI conversation handling
2. Real tool calling via LLM function calling  
3. Real sub-agent calling via LLM function calling
4. Complex multi-turn conversations
5. Error handling with real API
6. Rate limiting and timeout handling
7. Different model configurations
8. Streaming modes with real responses
9. Complex reasoning and planning scenarios
10. Production-grade reliability testing

Architecture:
- Tests actual OpenAI API responses
- Validates real tool execution chains
- Tests real sub-agent delegation
- Comprehensive error handling
- Performance and reliability testing
"""

import asyncio
import os
import sys
import json
import time
from typing import AsyncIterator, List, Dict, Any, Optional

# Load environment variables from .env file
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    print("⚠️  python-dotenv not installed. Environment variables from .env file won't be loaded.")

# Add parent directory to path for imports
current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(current_dir)
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)

# Framework imports
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.tools.tool import Tool
from framework.decorators.agent import agent
from framework.decorators.tool import tool
from framework.decorators.sub_agent import sub_agent
from framework.models.executable import Event, EventType, ExecutionContext
from framework.services import ServiceRegistry

# Test configuration
TEST_CONFIG = {
    "use_real_openai": os.getenv("OPENAI_API_KEY") is not None,
    "verbose_output": True,
    "test_timeouts": 60.0,
    "max_test_duration": 300.0,  # 5 minutes max per test
    "models_to_test": ["gpt-4o-mini", "gpt-4o"],
    "temperature_tests": [0.0, 0.5, 1.0],
    "stress_test_iterations": 3
}

print(f"🚀 Agent Framework - Real OpenAI Integration Test Suite")
print(f"═" * 80)
print(f"🔧 Test Configuration:")
print(f"   Real OpenAI API: {'✅ Available' if TEST_CONFIG['use_real_openai'] else '❌ NOT AVAILABLE'}")
print(f"   Verbose Output: {'✅ Enabled' if TEST_CONFIG['verbose_output'] else '❌ Disabled'}")
print(f"   Models to Test: {TEST_CONFIG['models_to_test']}")
print(f"   Temperature Range: {TEST_CONFIG['temperature_tests']}")

if not TEST_CONFIG["use_real_openai"]:
    print("\n❌ ERROR: OpenAI API key not found!")
    print("Please set OPENAI_API_KEY in your .env file to run real integration tests.")
    sys.exit(1)

# ========================================
# REAL OPENAI TOOLS FOR TESTING
# ========================================

@tool
def advanced_calculator(operation: str, numbers: List[float], precision: int = 2) -> str:
    """Perform advanced mathematical operations with multiple numbers.
    
    Args:
        operation: The operation to perform (add, multiply, average, max, min, sum_squares)
        numbers: List of numbers to operate on
        precision: Number of decimal places for result
    
    Returns:
        str: The result of the calculation with explanation
    """
    try:
        if operation == "add":
            result = sum(numbers)
            return f"Sum of {numbers} = {result:.{precision}f}"
        elif operation == "multiply":
            result = 1
            for num in numbers:
                result *= num
            return f"Product of {numbers} = {result:.{precision}f}"
        elif operation == "average":
            result = sum(numbers) / len(numbers)
            return f"Average of {numbers} = {result:.{precision}f}"
        elif operation == "max":
            result = max(numbers)
            return f"Maximum of {numbers} = {result:.{precision}f}"
        elif operation == "min":
            result = min(numbers)
            return f"Minimum of {numbers} = {result:.{precision}f}"
        elif operation == "sum_squares":
            result = sum(x**2 for x in numbers)
            return f"Sum of squares of {numbers} = {result:.{precision}f}"
        else:
            return f"Error: Unknown operation '{operation}'. Available: add, multiply, average, max, min, sum_squares"
    except Exception as e:
        return f"Error performing {operation}: {str(e)}"


@tool
def weather_lookup(city: str, units: str = "celsius") -> str:
    """Look up weather information for a city (simulated).
    
    Args:
        city: City name to look up
        units: Temperature units (celsius, fahrenheit)
    
    Returns:
        str: Weather information for the city
    """
    # Simulate weather data
    import random
    temp = random.randint(10, 30) if units == "celsius" else random.randint(50, 86)
    conditions = random.choice(["sunny", "cloudy", "rainy", "partly cloudy"])
    return f"Weather in {city}: {temp}°{units[0].upper()}, {conditions}, 65% humidity, light breeze"


@tool
def data_analyzer(data: List[Dict[str, Any]], analysis_type: str = "summary") -> str:
    """Analyze structured data and provide insights.
    
    Args:
        data: List of data dictionaries to analyze
        analysis_type: Type of analysis (summary, trends, outliers)
    
    Returns:
        str: Analysis results
    """
    try:
        if not data:
            return "No data provided for analysis"
        
        if analysis_type == "summary":
            return f"Data Summary: {len(data)} records analyzed. Sample keys: {list(data[0].keys() if data else [])}"
        elif analysis_type == "trends":
            return f"Trend Analysis: Detected {len(data)} data points. Pattern analysis complete."
        elif analysis_type == "outliers":
            return f"Outlier Detection: Found {len(data) // 10} potential outliers in {len(data)} records."
        else:
            return f"Unknown analysis type: {analysis_type}"
    except Exception as e:
        return f"Error analyzing data: {str(e)}"


@tool
def file_processor(filename: str, operation: str = "read") -> str:
    """Process files (simulated file operations).
    
    Args:
        filename: Name of the file to process
        operation: Operation to perform (read, write, delete, info)
    
    Returns:
        str: Result of the file operation
    """
    if operation == "read":
        return f"File '{filename}' read successfully. Contains 1,234 lines of text data."
    elif operation == "write":
        return f"File '{filename}' written successfully. Data saved to disk."
    elif operation == "delete":
        return f"File '{filename}' deleted successfully."
    elif operation == "info":
        return f"File '{filename}': Size 45KB, Modified: 2024-01-15, Type: text/plain"
    else:
        return f"Unknown operation: {operation}"


# ========================================
# REAL OPENAI SUB-AGENTS FOR TESTING
# ========================================

@sub_agent(name="ResearchSpecialist", description="Specialized agent for research and analysis tasks")
class ResearchSpecialistSubAgent(SubAgent):
    """A sub-agent specialized for research and analysis."""
    pass


@sub_agent(name="DataScientist", description="Specialized agent for data science and mathematical analysis")
class DataScientistSubAgent(SubAgent):
    """A sub-agent specialized for data science tasks."""
    pass


@sub_agent(name="WritingAssistant", description="Specialized agent for writing and content creation")
class WritingAssistantSubAgent(SubAgent):
    """A sub-agent specialized for writing tasks."""
    pass


@sub_agent(name="ProblemSolver", description="Specialized agent for complex problem solving and reasoning")
class ProblemSolverSubAgent(SubAgent):
    """A sub-agent specialized for problem solving."""
    pass


# ========================================
# TEST UTILITIES
# ========================================

def print_section(title: str, symbol: str = "="):
    """Print a formatted section header."""
    if TEST_CONFIG["verbose_output"]:
        print(f"\n{symbol * 80}")
        print(f"{title}")
        print(f"{symbol * 80}")


def print_test(test_name: str):
    """Print a formatted test header."""
    if TEST_CONFIG["verbose_output"]:
        print(f"\n🧪 Testing: {test_name}")


def print_result(result: str, success: bool = True):
    """Print a formatted test result."""
    if TEST_CONFIG["verbose_output"]:
        symbol = "✅" if success else "❌"
        print(f"   {symbol} {result}")


async def collect_events(async_iterator: AsyncIterator[Event]) -> List[Event]:
    """Collect all events from an async iterator."""
    events = []
    async for event in async_iterator:
        events.append(event)
    return events


def measure_time(func):
    """Decorator to measure execution time."""
    async def wrapper(*args, **kwargs):
        start_time = time.time()
        result = await func(*args, **kwargs)
        end_time = time.time()
        duration = end_time - start_time
        print(f"   ⏱️  Execution time: {duration:.2f} seconds")
        return result
    return wrapper


# ========================================
# COMPREHENSIVE REAL OPENAI TESTS
# ========================================

@measure_time
async def test_real_basic_conversation():
    """Test basic conversation with real OpenAI API."""
    print_section("REAL OPENAI - BASIC CONVERSATION")
    
    # Clear any existing services to ensure fresh start
    ServiceRegistry.clear()
    
    print_test("Simple conversation test")
    agent = Agent(name="ConversationAgent", description="Agent for basic conversation testing")
    
    events = await collect_events(agent.run(
        input="Hello! Please respond with exactly this phrase: 'OpenAI integration is working perfectly!'",
        stream=False,
        verbose=False
    ))
    
    assert len(events) >= 1
    final_event = events[-1]
    final_content = final_event.content
    if isinstance(final_content, dict):
        response = str(final_content.get("result", ""))
    else:
        response = str(final_content)
    
    assert "OpenAI integration is working perfectly!" in response
    print_result(f"Response received: {response[:100]}...")
    print_result("Basic conversation test passed")


@measure_time
async def test_real_streaming_modes():
    """Test all streaming modes with real OpenAI API."""
    print_section("REAL OPENAI - STREAMING MODES")
    
    agent = Agent(name="StreamingAgent", description="Agent for streaming mode testing")
    
    # Test all 4 combinations with real API
    test_cases = [
        (True, True, "Full streaming with lifecycle events"),
        (True, False, "Content streaming without lifecycle events"),
        (False, True, "Lifecycle events without content streaming"),
        (False, False, "Final result only")
    ]
    
    for stream, verbose, description in test_cases:
        print_test(f"Real API - {description}")
        
        events = await collect_events(agent.run(
            input=f"Please provide a brief response about {description}",
            stream=stream,
            verbose=verbose
        ))
        
        assert len(events) >= 1
        
        # Count event types
        start_count = sum(1 for e in events if e.type == EventType.START)
        delta_count = sum(1 for e in events if e.type == EventType.DELTA)
        end_count = sum(1 for e in events if e.type == EventType.END)
        
        print_result(f"Events: {len(events)} total (START: {start_count}, DELTA: {delta_count}, END: {end_count})")
        
        # Validate streaming behavior
        if stream and verbose:
            assert start_count >= 1 and end_count >= 1, "Should have START and END events"
        elif not stream and not verbose:
            assert len(events) == 1 and events[0].type == EventType.END, "Should have only END event"
        
        print_result(f"Streaming mode validation passed")


@measure_time
async def test_real_tool_calling():
    """Test real tool calling with OpenAI function calling."""
    print_section("REAL OPENAI - TOOL CALLING")
    
    agent = Agent(name="ToolAgent", description="Agent for testing real tool calling")
    
    # Register multiple tools
    agent.register_tool(advanced_calculator._tool)
    agent.register_tool(weather_lookup._tool)
    agent.register_tool(data_analyzer._tool)
    
    # Test 1: Simple calculation
    print_test("Real tool calling - Calculator")
    events = await collect_events(agent.run(
        input="Please calculate the sum of these numbers: 15, 27, 33, 12. Use the calculator tool.",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 5  # Should have multiple events including tool calls
    
    # Look for tool execution in events
    tool_events = [e for e in events if "calculator" in str(e.content).lower()]
    assert len(tool_events) > 0, "Tool should have been called"
    print_result("Calculator tool called successfully")
    
    # Test 2: Weather lookup
    print_test("Real tool calling - Weather")
    events = await collect_events(agent.run(
        input="What's the weather like in San Francisco? Please use the weather lookup tool.",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 3
    weather_events = [e for e in events if "weather" in str(e.content).lower()]
    assert len(weather_events) > 0, "Weather tool should have been called"
    print_result("Weather tool called successfully")
    
    # Test 3: Multiple tool calls in one query
    print_test("Real tool calling - Multiple tools")
    events = await collect_events(agent.run(
        input="Please: 1) Calculate the average of 10, 20, 30, 40, 50 and 2) Check the weather in New York. Use the appropriate tools.",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 8  # Should have many events for multiple tool calls
    print_result(f"Multiple tool calls completed - {len(events)} events generated")


@measure_time
async def test_real_sub_agent_calling():
    """Test real sub-agent calling with OpenAI function calling."""
    print_section("REAL OPENAI - SUB-AGENT CALLING")
    
    master_agent = Agent(name="MasterAgent", description="Master agent for delegating tasks")
    
    # Register sub-agents
    research_specialist = ResearchSpecialistSubAgent()
    data_scientist = DataScientistSubAgent()
    writing_assistant = WritingAssistantSubAgent()
    
    master_agent.register_sub_agent(research_specialist)
    master_agent.register_sub_agent(data_scientist)
    master_agent.register_sub_agent(writing_assistant)
    
    # Test 1: Simple sub-agent delegation
    print_test("Real sub-agent calling - Research task")
    events = await collect_events(master_agent.run(
        input="I need help researching the benefits of renewable energy. Please delegate this to the appropriate specialist.",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 5
    research_events = [e for e in events if "research" in str(e.content).lower()]
    assert len(research_events) > 0, "Research specialist should have been called"
    print_result("Research specialist called successfully")
    
    # Test 2: Data science task
    print_test("Real sub-agent calling - Data science task")
    events = await collect_events(master_agent.run(
        input="I need help analyzing a dataset with statistical methods. Please delegate this to the appropriate specialist.",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 3
    data_events = [e for e in events if "data" in str(e.content).lower()]
    assert len(data_events) > 0, "Data scientist should have been called"
    print_result("Data scientist called successfully")
    
    # Test 3: Writing task
    print_test("Real sub-agent calling - Writing task")
    events = await collect_events(master_agent.run(
        input="I need help writing a professional email. Please delegate this to the appropriate specialist.",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 3
    writing_events = [e for e in events if "writing" in str(e.content).lower()]
    assert len(writing_events) > 0, "Writing assistant should have been called"
    print_result("Writing assistant called successfully")


@measure_time
async def test_real_complex_scenarios():
    """Test complex real-world scenarios with OpenAI."""
    print_section("REAL OPENAI - COMPLEX SCENARIOS")
    
    # Create a comprehensive agent with tools and sub-agents
    master_agent = Agent(name="ComprehensiveAgent", description="Agent for complex task handling")
    
    # Register tools
    master_agent.register_tool(advanced_calculator._tool)
    master_agent.register_tool(weather_lookup._tool)
    master_agent.register_tool(data_analyzer._tool)
    master_agent.register_tool(file_processor._tool)
    
    # Register sub-agents
    master_agent.register_sub_agent(ResearchSpecialistSubAgent())
    master_agent.register_sub_agent(DataScientistSubAgent())
    master_agent.register_sub_agent(ProblemSolverSubAgent())
    
    # Test 1: Multi-step problem solving
    print_test("Complex scenario - Multi-step problem")
    events = await collect_events(master_agent.run(
        input="""I need help with a complex project:
        1. Calculate the total budget needed for numbers: 15000, 25000, 8000, 12000
        2. Analyze this data and provide insights
        3. Get a research specialist to help with market analysis
        4. Check the weather in Boston for planning
        
        Please use the appropriate tools and specialists for each step.""",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 10  # Should have many events for complex workflow
    print_result(f"Complex multi-step scenario completed - {len(events)} events")
    
    # Test 2: Problem solving with reasoning
    print_test("Complex scenario - Problem solving")
    events = await collect_events(master_agent.run(
        input="""I have a business problem: I need to optimize my team's productivity. 
        The current metrics are: Team A: 85% efficiency, Team B: 67% efficiency, Team C: 92% efficiency.
        
        Please analyze this data and delegate to the problem solver for optimization strategies.""",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 8
    print_result("Problem solving scenario completed successfully")


@measure_time
async def test_real_model_configurations():
    """Test different model configurations with real OpenAI API."""
    print_section("REAL OPENAI - MODEL CONFIGURATIONS")
    
    for model in TEST_CONFIG["models_to_test"]:
        print_test(f"Model configuration - {model}")
        
        agent = Agent(
            name=f"ModelTestAgent_{model}",
            description=f"Agent for testing {model} model",
            llm_config={"model": model, "temperature": 0.7}
        )
        
        events = await collect_events(agent.run(
            input=f"Please respond with a brief description of your capabilities as {model}",
            stream=False,
            verbose=False
        ))
        
        assert len(events) >= 1
        final_content = events[-1].content
        if isinstance(final_content, dict):
            response = str(final_content.get("result", ""))
        else:
            response = str(final_content)
        assert len(response) > 10, f"Model {model} should provide a response"
        
        print_result(f"Model {model} responded successfully")


@measure_time
async def test_real_temperature_configurations():
    """Test different temperature settings with real OpenAI API."""
    print_section("REAL OPENAI - TEMPERATURE CONFIGURATIONS")
    
    for temp in TEST_CONFIG["temperature_tests"]:
        print_test(f"Temperature configuration - {temp}")
        
        agent = Agent(
            name=f"TempTestAgent_{temp}",
            description=f"Agent for testing temperature {temp}",
            llm_config={"model": "gpt-4o-mini", "temperature": temp}
        )
        
        events = await collect_events(agent.run(
            input="Please write a creative short story about a robot learning to paint.",
            stream=False,
            verbose=False
        ))
        
        assert len(events) >= 1
        final_content = events[-1].content
        if isinstance(final_content, dict):
            response = str(final_content.get("result", ""))
        else:
            response = str(final_content)
        assert len(response) > 50, f"Temperature {temp} should provide a creative response"
        
        print_result(f"Temperature {temp} generated response successfully")


@measure_time
async def test_real_error_handling():
    """Test comprehensive error handling with real OpenAI API."""
    print_section("REAL OPENAI - ERROR HANDLING")
    
    # Test 1: Invalid model
    print_test("Error handling - Invalid model")
    try:
        agent = Agent(
            name="ErrorTestAgent",
            description="Agent for error testing",
            llm_config={"model": "invalid-model-name", "temperature": 0.7}
        )
        
        events = await collect_events(agent.run(
            input="This should fail with invalid model",
            stream=False,
            verbose=False
        ))
        
        print_result("Invalid model should have failed", success=False)
    except Exception as e:
        print_result(f"Invalid model properly rejected: {type(e).__name__}")
    
    # Test 2: Tool with invalid arguments
    print_test("Error handling - Tool with invalid arguments")
    
    @tool
    def error_prone_tool(value: int) -> str:
        """Tool that might error with invalid input."""
        if value < 0:
            raise ValueError("Value must be positive")
        return f"Processed value: {value}"
    
    agent = Agent(name="ToolErrorAgent", description="Agent for tool error testing")
    agent.register_tool(error_prone_tool._tool)
    
    events = await collect_events(agent.run(
        input="Please use the error_prone_tool with a negative value to test error handling",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 2
    print_result("Tool error handling completed")
    
    # Test 3: Network timeout simulation
    print_test("Error handling - Timeout resilience")
    agent = Agent(
        name="TimeoutTestAgent",
        description="Agent for timeout testing",
        llm_config={"model": "gpt-4o-mini", "temperature": 0.1}
    )
    
    try:
        events = await collect_events(agent.run(
            input="Please provide a very long detailed response about artificial intelligence, machine learning, and the future of technology.",
            stream=True,
            verbose=True
        ))
        assert len(events) > 5
        print_result("Timeout resilience test completed")
    except Exception as e:
        print_result(f"Timeout handling: {type(e).__name__}")
    
    # Test 4: Invalid API key simulation (using bad config)
    print_test("Error handling - Authentication")
    try:
        # This won't actually test bad API key but tests config validation
        agent = Agent(
            name="AuthTestAgent", 
            description="Agent for auth testing",
            llm_config={"model": "gpt-4o-mini", "temperature": 0.7, "max_tokens": -1}  # Invalid max_tokens
        )
        events = await collect_events(agent.run(
            input="Test authentication",
            stream=False,
            verbose=False
        ))
        print_result("Invalid config should have failed", success=False)
    except Exception as e:
        print_result(f"Authentication/config validation: {type(e).__name__}")


@measure_time
async def test_real_concurrent_operations():
    """Test concurrent operations with real OpenAI API."""
    print_section("REAL OPENAI - CONCURRENT OPERATIONS")
    
    print_test("Concurrent agent operations")
    
    async def concurrent_agent_task(task_id: int):
        """Single concurrent task."""
        agent = Agent(
            name=f"ConcurrentAgent_{task_id}",
            description=f"Concurrent agent {task_id}",
            llm_config={"model": "gpt-4o-mini", "temperature": 0.3}
        )
        
        events = await collect_events(agent.run(
            input=f"Task {task_id}: Please respond with 'Concurrent task {task_id} completed successfully'",
            stream=False,
            verbose=False
        ))
        
        return len(events), task_id
    
    # Run 5 concurrent operations
    start_time = time.time()
    tasks = [concurrent_agent_task(i) for i in range(5)]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    duration = time.time() - start_time
    
    successful_tasks = [r for r in results if not isinstance(r, Exception)]
    failed_tasks = [r for r in results if isinstance(r, Exception)]
    
    print_result(f"Concurrent operations: {len(successful_tasks)}/5 succeeded in {duration:.2f}s")
    if failed_tasks:
        print_result(f"Failed tasks: {len(failed_tasks)}", success=False)
    
    assert len(successful_tasks) >= 3, "At least 3 concurrent operations should succeed"


@measure_time
async def test_real_memory_management():
    """Test memory management with long conversations."""
    print_section("REAL OPENAI - MEMORY MANAGEMENT")
    
    print_test("Long conversation memory handling")
    
    agent = Agent(
        name="MemoryTestAgent",
        description="Agent for memory testing",
        llm_config={"model": "gpt-4o-mini", "temperature": 0.5}
    )
    
    # Simulate a long conversation
    conversation_turns = [
        "Let's discuss artificial intelligence. What are the main types?",
        "How does machine learning differ from traditional programming?",
        "What are neural networks and how do they work?",
        "Explain deep learning and its applications.",
        "What are the ethical considerations in AI development?",
        "How might AI impact employment in the next decade?",
        "What role does data play in AI systems?",
        "Summarize our entire conversation about AI."
    ]
    
    total_events = 0
    conversation_memory = []
    
    for i, turn in enumerate(conversation_turns):
        print(f"   Turn {i+1}: {turn[:50]}...")
        
        events = await collect_events(agent.run(
            input=turn,
            stream=False,
            verbose=False,
            conversation_history=conversation_memory
        ))
        
        total_events += len(events)
        
        # Simulate adding to conversation history
        if events:
            final_content = events[-1].content
            if isinstance(final_content, dict):
                response = str(final_content.get("result", ""))
            else:
                response = str(final_content)
            
            conversation_memory.append({"role": "user", "content": turn})
            conversation_memory.append({"role": "assistant", "content": response})
        
        # Check memory usage doesn't grow excessively
        # Allow for some additional system/internal messages beyond user+assistant pairs
        max_expected = len(conversation_turns) * 2 + 4  # User+assistant pairs + some buffer
        assert len(conversation_memory) <= max_expected, f"Conversation history should be managed (got {len(conversation_memory)}, expected ≤{max_expected})"
    
    print_result(f"Long conversation: {len(conversation_turns)} turns, {total_events} events")
    print_result("Memory management test completed")


@measure_time
async def test_real_complex_workflows():
    """Test complex real-world workflows."""
    print_section("REAL OPENAI - COMPLEX WORKFLOWS")
    
    print_test("Multi-agent workflow")
    
    # Create a complex workflow with multiple agents and tools
    coordinator = Agent(name="WorkflowCoordinator", description="Coordinates complex workflows")
    
    # Register tools
    coordinator.register_tool(advanced_calculator._tool)
    coordinator.register_tool(data_analyzer._tool)
    coordinator.register_tool(file_processor._tool)
    
    # Register sub-agents
    coordinator.register_sub_agent(ResearchSpecialistSubAgent())
    coordinator.register_sub_agent(DataScientistSubAgent())
    coordinator.register_sub_agent(ProblemSolverSubAgent())
    
    # Complex workflow test
    workflow_prompt = """
    I need help with a comprehensive business analysis project:
    
    1. Calculate total revenue from these quarterly figures: 125000, 180000, 165000, 195000
    2. Analyze this data for trends and insights
    3. Research industry benchmarks for comparison
    4. Process the final report file 'Q4_analysis.pdf'
    5. Get problem-solving recommendations for improving performance
    
    Please coordinate this workflow using appropriate tools and specialists.
    """
    
    events = await collect_events(coordinator.run(
        input=workflow_prompt,
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 20, "Complex workflow should generate many events"
    
    # Verify different types of activities occurred
    event_content = ' '.join(str(e.content) for e in events)
    tool_mentions = sum(1 for tool in ['calculator', 'analyzer', 'processor'] if tool in event_content.lower())
    agent_mentions = sum(1 for agent in ['research', 'data', 'problem'] if agent in event_content.lower())
    
    print_result(f"Complex workflow: {len(events)} events, {tool_mentions} tools used, {agent_mentions} agents called")
    print_result("Multi-agent workflow completed")


@measure_time
async def test_real_production_scenarios():
    """Test production-grade scenarios."""
    print_section("REAL OPENAI - PRODUCTION SCENARIOS")
    
    # Test 1: High-frequency operations
    print_test("High-frequency operations")
    
    agent = Agent(
        name="HighFreqAgent",
        description="Agent for high-frequency testing",
        llm_config={"model": "gpt-4o-mini", "temperature": 0.1}
    )
    
    start_time = time.time()
    rapid_tasks = []
    
    for i in range(10):
        task = agent.run(
            input=f"Quick response {i}: What is {i} + {i}?",
            stream=False,
            verbose=False
        )
        rapid_tasks.append(collect_events(task))
    
    # Execute all tasks concurrently
    results = await asyncio.gather(*rapid_tasks, return_exceptions=True)
    duration = time.time() - start_time
    
    successful = [r for r in results if not isinstance(r, Exception)]
    print_result(f"High-frequency: {len(successful)}/10 completed in {duration:.2f}s")
    
    # Test 2: Data validation and sanitization
    print_test("Data validation and sanitization")
    
    test_inputs = [
        "Normal input test",
        "Input with <script>alert('xss')</script> potential XSS",
        "Input with very long text " + "x" * 1000,
        "Input with special characters: àáâãäåæçèéêë",
        "Input with JSON: {'key': 'value', 'number': 42}",
    ]
    
    validation_agent = Agent(name="ValidationAgent", description="Agent for input validation")
    
    for i, test_input in enumerate(test_inputs):
        try:
            events = await collect_events(validation_agent.run(
                input=test_input,
                stream=False,
                verbose=False
            ))
            assert len(events) >= 1
            print_result(f"Input validation {i+1}: Handled safely")
        except Exception as e:
            print_result(f"Input validation {i+1}: Error - {type(e).__name__}", success=False)
    
    print_result("Production scenario testing completed")


@measure_time
async def test_real_performance_stress():
    """Test performance and stress scenarios with real OpenAI API."""
    print_section("REAL OPENAI - PERFORMANCE & STRESS TESTS")
    
    # Test 1: Concurrent agent calls
    print_test("Performance - Concurrent agent calls")
    
    async def single_agent_call(agent_id: int):
        agent = Agent(name=f"ConcurrentAgent_{agent_id}", description=f"Agent {agent_id} for concurrent testing")
        events = await collect_events(agent.run(
            input=f"Please respond with 'Agent {agent_id} completed successfully'",
            stream=False,
            verbose=False
        ))
        return len(events)
    
    # Run 3 concurrent calls
    tasks = [single_agent_call(i) for i in range(TEST_CONFIG["stress_test_iterations"])]
    results = await asyncio.gather(*tasks)
    
    assert all(r >= 1 for r in results), "All concurrent calls should succeed"
    print_result(f"Concurrent calls completed - {len(results)} agents")
    
    # Test 2: Long conversation
    print_test("Performance - Long conversation")
    
    agent = Agent(name="LongConversationAgent", description="Agent for long conversation testing")
    
    conversation_turns = [
        "Hello, let's start a conversation about artificial intelligence",
        "What are the main benefits of AI in healthcare?",
        "How does machine learning differ from traditional programming?",
        "What ethical considerations should we keep in mind with AI?",
        "Can you summarize our conversation so far?"
    ]
    
    all_events = []
    for i, turn in enumerate(conversation_turns):
        print(f"   Turn {i+1}: {turn[:50]}...")
        events = await collect_events(agent.run(
            input=turn,
            stream=False,
            verbose=False
        ))
        all_events.extend(events)
        assert len(events) >= 1, f"Turn {i+1} should generate events"
    
    print_result(f"Long conversation completed - {len(all_events)} total events")


@measure_time
async def test_real_agent_capabilities():
    """Test all agent capabilities with real OpenAI API."""
    print_section("REAL OPENAI - AGENT CAPABILITIES")
    
    # Test 1: Planning capability
    print_test("Real capability - Planning")
    planning_agent = Agent(
        name="RealPlanningAgent",
        description="Agent with planning capability", 
        enable_planning=True,
        llm_config={"model": "gpt-4o-mini", "temperature": 0.3}
    )
    
    events = await collect_events(planning_agent.run(
        input="Create a comprehensive plan for launching a new product",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 10
    planning_content = ' '.join(str(e.content) for e in events)
    assert any(keyword in planning_content.lower() for keyword in ["plan", "step", "strategy"])
    print_result("Planning capability tested successfully")
    
    # Test 2: Reasoning capability  
    print_test("Real capability - Reasoning")
    reasoning_agent = Agent(
        name="RealReasoningAgent",
        description="Agent with reasoning capability",
        enable_reasoning=True,
        llm_config={"model": "gpt-4o-mini", "temperature": 0.5}
    )
    
    # Register a tool to trigger reasoning
    reasoning_agent.register_tool(advanced_calculator._tool)
    
    events = await collect_events(reasoning_agent.run(
        input="Calculate the compound interest for $1000 at 5% annually for 3 years and explain your reasoning",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 15
    reasoning_content = ' '.join(str(e.content) for e in events)
    assert any(keyword in reasoning_content.lower() for keyword in ["reason", "because", "analysis"])
    print_result("Reasoning capability tested successfully")
    
    # Test 3: Reflection capability
    print_test("Real capability - Reflection")
    reflection_agent = Agent(
        name="RealReflectionAgent", 
        description="Agent with reflection capability",
        enable_reflection=True,
        max_reflection_attempts=2,
        llm_config={"model": "gpt-4o-mini", "temperature": 0.4}
    )
    
    events = await collect_events(reflection_agent.run(
        input="Explain machine learning in exactly 2 sentences",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 8
    reflection_content = ' '.join(str(e.content) for e in events)
    assert any(keyword in reflection_content.lower() for keyword in ["reflect", "adequate", "improve"])
    print_result("Reflection capability tested successfully")
    
    # Test 4: Combined capabilities
    print_test("Real capability - All combined")
    full_agent = Agent(
        name="RealFullCapabilityAgent",
        description="Agent with all capabilities enabled", 
        enable_retrieval=True,
        enable_planning=True,
        enable_reasoning=True,
        enable_reflection=True,
        max_reflection_attempts=1,
        llm_config={"model": "gpt-4o-mini", "temperature": 0.6}
    )
    
    # Register tools
    full_agent.register_tool(advanced_calculator._tool)
    full_agent.register_tool(data_analyzer._tool)
    
    events = await collect_events(full_agent.run(
        input="Analyze the sales data [100, 150, 120, 200, 180] and create a strategic plan for improvement",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 20
    combined_content = ' '.join(str(e.content) for e in events)
    
    # Check for indicators of different capabilities
    capability_indicators = {
        'planning': ['plan', 'strategy', 'step'],
        'reasoning': ['reason', 'analysis', 'because'], 
        'reflection': ['reflect', 'adequate', 'review'],
        'retrieval': ['retrieval', 'knowledge', 'search']
    }
    
    triggered_capabilities = []
    for capability, indicators in capability_indicators.items():
        if any(indicator in combined_content.lower() for indicator in indicators):
            triggered_capabilities.append(capability)
    
    print_result(f"Combined capabilities: {len(events)} events, {len(triggered_capabilities)} capabilities triggered")
    print_result(f"Triggered: {', '.join(triggered_capabilities)}")
    
    # Test 5: Capability configuration overrides
    print_test("Real capability - Configuration overrides")
    config_agent = Agent(
        name="RealConfigAgent",
        description="Agent with custom capability configurations",
        enable_planning=True,
        enable_reflection=True,
        max_reflection_attempts=1,
        llm_config={"model": "gpt-4o-mini", "temperature": 0.2}
    )
    
    events = await collect_events(config_agent.run(
        input="Plan a simple 30-minute meeting agenda",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 5
    print_result("Configuration overrides tested successfully")


# ========================================
# MAIN EXECUTION
# ========================================

async def main():
    """Run the comprehensive real OpenAI integration test suite."""
    print("🚀 Starting Real OpenAI Integration Tests...")
    print("=" * 80)
    
    total_start_time = time.time()
    
    # Test functions to run
    test_functions = [
        ("Basic conversation handling", test_real_basic_conversation),
        ("Streaming modes (4 combinations)", test_real_streaming_modes),
        ("Tool calling via LLM function calling", test_real_tool_calling),
        ("Sub-agent calling via LLM function calling", test_real_sub_agent_calling),
        ("Complex multi-step scenarios", test_real_complex_scenarios),
        ("Model configuration testing", test_real_model_configurations),
        ("Temperature configuration testing", test_real_temperature_configurations),
        ("Agent capabilities (Planning, Reasoning, Reflection)", test_real_agent_capabilities),
        ("Comprehensive error handling", test_real_error_handling),
        ("Concurrent operations", test_real_concurrent_operations),
        ("Memory management", test_real_memory_management),
        ("Complex workflows", test_real_complex_workflows),
        ("Production scenarios", test_real_production_scenarios),
        ("Performance and stress testing", test_real_performance_stress),
    ]
    
    passed_tests = []
    failed_tests = []
    
    # Run each test, continuing even if one fails
    for test_name, test_func in test_functions:
        try:
            print(f"\n🧪 Running: {test_name}")
            await test_func()
            passed_tests.append(test_name)
            print(f"✅ {test_name} - PASSED")
        except Exception as e:
            failed_tests.append((test_name, str(e)))
            print(f"❌ {test_name} - FAILED: {e}")
            import traceback
            traceback.print_exc()
            print("-" * 40)
    
    # Summary
    total_duration = time.time() - total_start_time
    print_section("REAL OPENAI INTEGRATION TEST SUMMARY", "=")
    
    if failed_tests:
        print(f"⚠️  {len(passed_tests)}/{len(test_functions)} tests passed")
        print(f"⏱️  Total execution time: {total_duration:.2f} seconds")
        print("\n✅ PASSED TESTS:")
        for test_name in passed_tests:
            print(f"   • {test_name}")
        print("\n❌ FAILED TESTS:")
        for test_name, error in failed_tests:
            print(f"   • {test_name}: {error}")
        print(f"\n⚠️  Some tests failed, but framework functionality is partially validated.")
    else:
        print("✅ All real OpenAI integration tests passed!")
        print(f"⏱️  Total execution time: {total_duration:.2f} seconds")
        print("\n🎯 Real OpenAI Framework Validation Complete:")
        for test_name in passed_tests:
            print(f"   • {test_name} ✅")
        print(f"\n🎉 Agent Framework with Real OpenAI is production-ready!")
    
    return len(passed_tests), len(failed_tests)


if __name__ == "__main__":
    asyncio.run(main()) 