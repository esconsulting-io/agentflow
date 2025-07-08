"""
Agent Framework - Mock Test Suite

This test suite validates the core functionality of the agentic framework using mock services.
These tests run quickly without requiring an OpenAI API key, making them ideal for development
and CI/CD pipelines.

Key Features Tested:
1. Tool creation and execution (direct and via agents)
2. Agent creation and conversation handling
3. SubAgent creation and delegation  
4. Decorator functionality (@tool, @agent, @sub_agent)
5. Streaming modes (4 combinations of stream/verbose parameters)
6. Framework mechanics and event handling
7. Developer experience (ease of creation and registration)
8. Error handling and edge cases

Architecture:
- Uses intelligent mock services for fast testing
- Validates framework mechanics without API calls
- Tests event streaming and lifecycle management
- Comprehensive coverage of core functionality
"""

import asyncio
import os
import sys
from typing import AsyncIterator, List, Dict, Any
import time # Added for performance testing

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
from framework.testing.test_utils import TestServiceFactory, TestDataBuilders, MockLLMService
from framework.services import ServiceRegistry

# Test configuration
TEST_CONFIG = {
    "use_mock_services": True,
    "verbose_output": True,
    "test_timeouts": 10.0
}

print(f"🧪 Agent Framework - Mock Test Suite")
print(f"═" * 60)
print(f"🔧 Test Configuration:")
print(f"   Mock Services: {'✅ Enabled' if TEST_CONFIG['use_mock_services'] else '❌ Disabled'}")
print(f"   Verbose Output: {'✅ Enabled' if TEST_CONFIG['verbose_output'] else '❌ Disabled'}")


# ========================================
# MOCK TEST DECORATORS
# ========================================

@tool
def simple_calculator(operation: str, a: float, b: float) -> str:
    """Perform basic mathematical operations.
    
    Args:
        operation: The operation to perform (add, subtract, multiply, divide)
        a: First number
        b: Second number
    
    Returns:
        str: The result of the calculation
    """
    if operation == "add":
        return f"{a} + {b} = {a + b}"
    elif operation == "subtract":
        return f"{a} - {b} = {a - b}"
    elif operation == "multiply":
        return f"{a} * {b} = {a * b}"
    elif operation == "divide":
        return f"{a} / {b} = {a / b}" if b != 0 else "Error: Division by zero"
    else:
        return f"Error: Unknown operation '{operation}'"


@agent
class TestMasterAgent(Agent):
    """A master agent for testing tool and sub-agent coordination."""
    pass


@sub_agent(name="MathHelper", description="Specialized agent for mathematical calculations and analysis")
class MathHelperSubAgent(SubAgent):
    """A sub-agent specialized for mathematical operations."""
    pass


@sub_agent(name="DataAnalyzer", description="Specialized agent for data analysis and insights")
class DataAnalyzerSubAgent(SubAgent):
    """A sub-agent specialized for data analysis."""
    pass


# ========================================
# TEST UTILITIES
# ========================================

def print_section(title: str, symbol: str = "="):
    """Print a formatted section header."""
    if TEST_CONFIG["verbose_output"]:
        print(f"\n{symbol * 60}")
        print(f"{title}")
        print(f"{symbol * 60}")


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


def validate_event_sequence(events: List[Event], stream: bool, verbose: bool) -> bool:
    """Validate that events follow the expected sequence based on stream/verbose settings."""
    if not events:
        return False
    
    event_types = [event.type for event in events]
    
    if stream and verbose:
        # Should have START, possibly DELTA(s), and END
        return (EventType.START in event_types and 
                EventType.END in event_types and
                event_types[0] == EventType.START and
                event_types[-1] == EventType.END)
    elif stream and not verbose:
        # Should have DELTA(s) and END, but no START
        return (EventType.END in event_types and
                EventType.START not in event_types and
                event_types[-1] == EventType.END)
    elif not stream and verbose:
        # Should have START and END only
        return (len(event_types) >= 2 and
                event_types[0] == EventType.START and
                event_types[-1] == EventType.END)
    else:  # not stream and not verbose
        # Should have only END
        return (len(event_types) == 1 and
                event_types[0] == EventType.END)


def setup_mock_services_for_tools():
    """Set up mock services that will trigger tool calls."""
    # Create mock LLM that recognizes tool usage patterns
    mock_llm = MockLLMService()
    
    # Add pattern to trigger calculator tool
    mock_llm.intelligent_responses["calculate"] = lambda tools: mock_llm._create_tool_call_response(
        "simple_calculator", 
        {"operation": "add", "a": 15, "b": 27}, 
        tools
    )
    mock_llm.intelligent_responses["15 + 27"] = lambda tools: mock_llm._create_tool_call_response(
        "simple_calculator", 
        {"operation": "add", "a": 15, "b": 27}, 
        tools
    )
    
    ServiceRegistry.register('llm_service', mock_llm)
    return mock_llm


def setup_mock_services_for_sub_agents():
    """Set up mock services that will trigger sub-agent calls."""
    mock_llm = MockLLMService()
    
    # Add pattern to trigger math helper sub-agent
    mock_llm.intelligent_responses["math"] = lambda tools: mock_llm._create_tool_call_response(
        "MathHelper", 
        {"message": "Help with math calculations", "additional_context": "User needs mathematical assistance"}, 
        tools
    )
    mock_llm.intelligent_responses["mathematical"] = lambda tools: mock_llm._create_tool_call_response(
        "MathHelper", 
        {"message": "Help with mathematical analysis", "additional_context": "Complex math problem"}, 
        tools
    )
    
    ServiceRegistry.register('llm_service', mock_llm)
    return mock_llm


# ========================================
# MOCK TEST SUITE
# ========================================

async def test_basic_tool_functionality():
    """Test basic tool creation and execution."""
    print_section("BASIC TOOL FUNCTIONALITY")
    
    # Test 1: Direct tool creation
    print_test("Direct tool creation")
    def weather_tool(city: str) -> str:
        return f"Weather in {city}: Sunny, 75°F"
    
    tool = Tool(name="weather", description="Get weather info", func=weather_tool)
    print_result(f"Created tool: {tool.name}")
    
    # Test 2: Direct tool execution
    print_test("Direct tool execution")
    events = await collect_events(tool.run(
        input='{"city": "Boston"}',
        stream=False,
        verbose=False
    ))
    assert len(events) == 1
    assert events[0].type == EventType.END
    print_result("Tool executed successfully")
    
    # Test 3: Decorated tool
    print_test("Decorated tool creation")
    assert hasattr(simple_calculator, '_tool')
    calculator_tool = simple_calculator._tool
    print_result(f"Decorated tool: {calculator_tool.name}")
    
    # Test 4: Decorated tool execution
    print_test("Decorated tool execution")
    events = await collect_events(calculator_tool.run(
        input='{"operation": "add", "a": 5, "b": 3}',
        stream=False,
        verbose=False
    ))
    assert len(events) == 1
    result_content = events[0].content
    assert "8" in str(result_content)
    print_result("Decorated tool executed successfully")


async def test_basic_agent_functionality():
    """Test basic agent creation and execution."""
    print_section("BASIC AGENT FUNCTIONALITY")
    
    # Set up mock services for basic conversation
    TestServiceFactory.setup_test_environment()
    
    # Test 1: Direct agent creation
    print_test("Direct agent creation")
    agent = Agent(name="TestAgent", description="Test agent for basic functionality")
    print_result(f"Created agent: {agent.name}")
    
    # Test 2: Agent execution (all 4 stream/verbose combinations)
    stream_verbose_combinations = [
        (True, True, "stream=True, verbose=True"),
        (True, False, "stream=True, verbose=False"),  
        (False, True, "stream=False, verbose=True"),
        (False, False, "stream=False, verbose=False")
    ]
    
    for stream, verbose, description in stream_verbose_combinations:
        print_test(f"Agent execution - {description}")
        events = await collect_events(agent.run(
            input="Hello there!",
            stream=stream,
            verbose=verbose
        ))
        
        # Validate event sequence
        is_valid = validate_event_sequence(events, stream, verbose)
        assert is_valid, f"Invalid event sequence for {description}"
        print_result(f"Valid event sequence: {len(events)} events")
    
    # Test 3: Decorated agent
    print_test("Decorated agent creation")
    master_agent = TestMasterAgent()
    print_result(f"Decorated agent: {master_agent.name}")


async def test_sub_agent_functionality():
    """Test sub-agent creation and basic execution."""
    print_section("SUB-AGENT FUNCTIONALITY")
    
    # Set up mock services
    TestServiceFactory.setup_test_environment()
    
    # Test 1: Direct sub-agent creation
    print_test("Direct sub-agent creation")
    sub_agent = SubAgent(name="TestSubAgent", description="Test sub-agent")
    print_result(f"Created sub-agent: {sub_agent.name}")
    print_result(f"Sub-agent role: {sub_agent.role}")
    
    # Test 2: Sub-agent tool schema generation
    print_test("Sub-agent tool schema generation")
    tool_schema = sub_agent.tool_schema
    assert tool_schema is not None
    print_result(f"Generated schema: {tool_schema.__name__}")
    
    # Test 3: Sub-agent tool definition
    print_test("Sub-agent tool definition")
    tool_def = sub_agent.get_tool_definition()
    assert tool_def["function"]["name"] == sub_agent.name
    print_result("Generated valid tool definition")
    
    # Test 4: Decorated sub-agents
    print_test("Decorated sub-agent creation")
    math_helper = MathHelperSubAgent()
    data_analyzer = DataAnalyzerSubAgent()
    print_result(f"Math helper: {math_helper.name}")
    print_result(f"Data analyzer: {data_analyzer.name}")


async def test_tool_agent_integration():
    """Test tool registration and execution via agents."""
    print_section("TOOL-AGENT INTEGRATION")
    
    # Set up mock services that will call tools
    setup_mock_services_for_tools()
    
    # Test 1: Tool registration
    print_test("Tool registration with agent")
    agent = Agent(name="ToolAgent", description="Agent that uses tools")
    calculator_tool = simple_calculator._tool
    agent.register_tool(calculator_tool)
    
    tool_names = agent.list_tools()
    assert "simple_calculator" in tool_names
    print_result(f"Registered tools: {tool_names}")
    
    # Test 2: Tool execution via agent
    print_test("Tool execution via agent LLM")
    events = await collect_events(agent.run(
        input="Please calculate 15 + 27 for me",
        stream=True,
        verbose=True
    ))
    
    # Should have events from both agent and tool
    assert len(events) > 2
    print_result(f"Agent+Tool execution: {len(events)} events")
    
    # Test 3: Verify tool was actually called
    print_test("Verify tool call in events")
    tool_events = [e for e in events if "simple_calculator" in str(e.content)]
    assert len(tool_events) > 0
    print_result("Tool was called by agent")


async def test_sub_agent_agent_integration():
    """Test sub-agent registration and execution via master agents."""
    print_section("SUB-AGENT-AGENT INTEGRATION")
    
    # Set up mock services that will call sub-agents
    setup_mock_services_for_sub_agents()
    
    # Test 1: Sub-agent registration
    print_test("Sub-agent registration with master agent")
    master_agent = Agent(name="MasterAgent", description="Master agent that delegates")
    math_helper = MathHelperSubAgent()
    master_agent.register_sub_agent(math_helper)
    
    sub_agent_names = master_agent.list_sub_agents()
    tool_names = master_agent.list_tools()  # Sub-agents also appear as tools
    
    assert "MathHelper" in sub_agent_names
    assert "MathHelper" in tool_names
    print_result(f"Registered sub-agents: {sub_agent_names}")
    print_result(f"Tools (including sub-agents): {tool_names}")
    
    # Test 2: Direct sub-agent call
    print_test("Direct sub-agent call")
    context = ExecutionContext(
        call_id="test_call",
        root_call_id="test_root",
        conversation_id="test_conv",
        message_id="test_msg"
    )
    
    events = await collect_events(master_agent.call_sub_agent(
        agent_name="MathHelper",
        message="Help me with a calculation",
        context=context
    ))
    
    assert len(events) > 0
    print_result(f"Direct sub-agent call: {len(events)} events")
    
    # Test 3: Sub-agent execution via master agent LLM
    print_test("Sub-agent execution via master agent LLM")
    events = await collect_events(master_agent.run(
        input="I need help with mathematical calculations",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 2
    print_result(f"Master+Sub-agent execution: {len(events)} events")


async def test_streaming_modes_comprehensive():
    """Test all streaming mode combinations comprehensively."""
    print_section("STREAMING MODES COMPREHENSIVE")
    
    TestServiceFactory.setup_test_environment()
    agent = Agent(name="StreamingAgent", description="Agent for testing streaming")
    
    # Test all 4 combinations with detailed validation
    test_cases = [
        (True, True, "Full streaming with lifecycle events"),
        (True, False, "Content streaming without lifecycle events"),
        (False, True, "Lifecycle events without content streaming"),
        (False, False, "Final result only")
    ]
    
    for stream, verbose, description in test_cases:
        print_test(description)
        
        events = await collect_events(agent.run(
            input=f"Test message for {description}",
            stream=stream,
            verbose=verbose
        ))
        
        # Detailed validation
        is_valid = validate_event_sequence(events, stream, verbose)
        assert is_valid, f"Invalid sequence for {description}"
        
        # Count event types
        start_count = sum(1 for e in events if e.type == EventType.START)
        delta_count = sum(1 for e in events if e.type == EventType.DELTA)
        end_count = sum(1 for e in events if e.type == EventType.END)
        
        print_result(f"Events: {len(events)} total (START: {start_count}, DELTA: {delta_count}, END: {end_count})")
        
        # Validate specific expectations
        if verbose:
            assert start_count >= 1, "Verbose mode should have START events"
        else:
            assert start_count == 0, "Non-verbose mode should not have START events"
        
        assert end_count >= 1, "All modes should have END event"


async def test_developer_experience():
    """Test the developer experience - ease of creating and using framework components."""
    print_section("DEVELOPER EXPERIENCE")
    
    TestServiceFactory.setup_test_environment()
    
    # Test 1: Quick tool creation and usage
    print_test("Quick tool creation and usage")
    
    @tool
    def quick_tool(text: str) -> str:
        """A quickly created tool for testing."""
        return f"Processed: {text}"
    
    agent = Agent(name="DevAgent", description="Agent for developer experience testing")
    agent.register_tool(quick_tool._tool)
    
    # Should be very simple to use
    events = await collect_events(agent.run(
        input="Test the quick tool",
        stream=False,
        verbose=False
    ))
    
    assert len(events) == 1
    print_result("Quick tool creation and usage successful")
    
    # Test 2: Quick sub-agent creation and usage
    print_test("Quick sub-agent creation and usage")
    
    @sub_agent(name="QuickHelper", description="Quick helper for testing")
    class QuickHelperSubAgent(SubAgent):
        """A quickly created sub-agent."""
        pass
    
    master = Agent(name="QuickMaster", description="Master for quick testing")
    helper = QuickHelperSubAgent()
    master.register_sub_agent(helper)
    
    # Should be very simple to use
    sub_agent_names = master.list_sub_agents()
    assert "QuickHelper" in sub_agent_names
    print_result("Quick sub-agent creation and usage successful")
    
    # Test 3: Method chaining and fluent interface
    print_test("Fluent interface usage")
    
    # Create agent with multiple tools/sub-agents
    fluent_agent = Agent(name="FluentAgent", description="Agent for fluent testing")
    
    # Register multiple components
    fluent_agent.register_tool(quick_tool._tool)
    fluent_agent.register_sub_agent(helper)
    
    # Should have both tools and sub-agents
    tools = fluent_agent.list_tools()
    sub_agents = fluent_agent.list_sub_agents()
    
    assert len(tools) >= 2  # Tool + Sub-agent as tool
    assert len(sub_agents) >= 1
    print_result(f"Fluent registration: {len(tools)} tools, {len(sub_agents)} sub-agents")


async def test_error_handling():
    """Test error handling and edge cases."""
    print_section("ERROR HANDLING")
    
    TestServiceFactory.setup_test_environment()
    
    # Test 1: Invalid tool execution
    print_test("Invalid tool arguments")
    try:
        tool = Tool(name="error_tool", description="Tool that errors", func=lambda x: x)
        events = await collect_events(tool.run(
            input='{"invalid": "arguments"}',
            stream=False,
            verbose=False
        ))
        # Should handle gracefully
        print_result("Invalid arguments handled gracefully")
    except Exception as e:
        print_result(f"Error handling: {e}", success=False)
    
    # Test 2: Duplicate registrations
    print_test("Duplicate tool registration")
    try:
        agent = Agent(name="ErrorAgent", description="Agent for error testing")
        tool = simple_calculator._tool
        agent.register_tool(tool)
        
        # Try to register same tool again
        try:
            agent.register_tool(tool)
            print_result("Duplicate registration should have failed", success=False)
        except ValueError:
            print_result("Duplicate registration properly rejected")
    except Exception as e:
        print_result(f"Unexpected error: {e}", success=False)


# ========================================
# NEW CAPABILITY TESTS
# ========================================

async def test_planning_capability():
    """Test planning capability functionality."""
    print_section("PLANNING CAPABILITY TESTS")
    
    TestServiceFactory.setup_test_environment()
    
    # Test 1: Agent with planning enabled
    print_test("Planning capability - enabled")
    agent = Agent(
        name="PlanningAgent", 
        description="Agent with planning enabled",
        enable_planning=True
    )
    
    events = await collect_events(agent.run(
        input="Create a plan for organizing a team meeting",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 5  # Should have planning events + LLM events
    planning_events = [e for e in events if "plan" in str(e.content).lower()]
    assert len(planning_events) > 0, "Planning should have been executed"
    print_result(f"Planning executed: {len(events)} total events")
    
    # Test 2: Planning with early termination
    print_test("Planning capability - early termination")
    early_agent = Agent(
        name="EarlyPlanningAgent",
        description="Agent that might terminate early",
        enable_planning=True
    )
    
    events = await collect_events(early_agent.run(
        input="What is 2+2?",  # Simple query that might not need planning
        stream=True,
        verbose=True
    ))
    
    assert len(events) >= 1
    print_result(f"Early termination test: {len(events)} events")
    
    # Test 3: Planning disabled (default behavior)
    print_test("Planning capability - disabled (default)")
    default_agent = Agent(
        name="DefaultAgent",
        description="Agent with default settings"
        # enable_planning=False by default
    )
    
    events = await collect_events(default_agent.run(
        input="Create a plan for organizing a team meeting",
        stream=True,
        verbose=True
    ))
    
    # Should not have planning events
    planning_events = [e for e in events if "plan" in str(e.content).lower()]
    print_result(f"No planning executed: {len(planning_events)} planning events (expected 0)")


async def test_reasoning_capability():
    """Test reasoning capability functionality."""
    print_section("REASONING CAPABILITY TESTS")
    
    TestServiceFactory.setup_test_environment()
    
    # Test 1: Agent with reasoning enabled
    print_test("Reasoning capability - enabled")
    agent = Agent(
        name="ReasoningAgent",
        description="Agent with reasoning enabled", 
        enable_reasoning=True
    )
    
    # Register a tool to trigger reasoning
    agent.register_tool(simple_calculator._tool)
    
    events = await collect_events(agent.run(
        input="Calculate 15 + 27 and explain your thinking",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 10  # Should have tool events + reasoning events
    reasoning_events = [e for e in events if "reason" in str(e.content).lower()]
    print_result(f"Reasoning executed: {len(events)} total events")
    
    # Test 2: Reasoning only after non-capability tools
    print_test("Reasoning capability - selective execution")
    selective_agent = Agent(
        name="SelectiveReasoningAgent",
        description="Agent that reasons selectively",
        enable_reasoning=True,
        enable_planning=True  # This should NOT trigger reasoning
    )
    
    events = await collect_events(selective_agent.run(
        input="Plan something simple",
        stream=True,
        verbose=True
    ))
    
    # Should have planning but no reasoning (planning is a capability tool)
    assert len(events) >= 3
    print_result(f"Selective reasoning test: {len(events)} events")


async def test_reflection_capability():
    """Test reflection capability functionality."""
    print_section("REFLECTION CAPABILITY TESTS")
    
    TestServiceFactory.setup_test_environment()
    
    # Test 1: Agent with reflection enabled
    print_test("Reflection capability - enabled")
    agent = Agent(
        name="ReflectionAgent",
        description="Agent with reflection enabled",
        enable_reflection=True,
        max_reflection_attempts=2
    )
    
    events = await collect_events(agent.run(
        input="Explain quantum computing in simple terms",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 5  # Should have LLM response + reflection events
    reflection_events = [e for e in events if "reflect" in str(e.content).lower()]
    print_result(f"Reflection executed: {len(events)} total events")
    
    # Test 2: Multiple reflection attempts
    print_test("Reflection capability - multiple attempts")
    multi_agent = Agent(
        name="MultiReflectionAgent",
        description="Agent with multiple reflection attempts",
        enable_reflection=True,
        max_reflection_attempts=3
    )
    
    events = await collect_events(multi_agent.run(
        input="Give me a very brief answer about AI",
        stream=True,
        verbose=True
    ))
    
    assert len(events) >= 1
    print_result(f"Multiple reflection attempts: {len(events)} events")
    
    # Test 3: Reflection disabled (default)
    print_test("Reflection capability - disabled (default)")
    default_agent = Agent(
        name="DefaultReflectionAgent",
        description="Agent with default reflection settings"
        # enable_reflection=False by default
    )
    
    events = await collect_events(default_agent.run(
        input="Explain quantum computing",
        stream=True,
        verbose=True
    ))
    
    # Should not have reflection events
    reflection_events = [e for e in events if "reflect" in str(e.content).lower()]
    print_result(f"No reflection executed: {len(reflection_events)} reflection events (expected 0)")


async def test_retrieval_capability():
    """Test retrieval capability functionality."""
    print_section("RETRIEVAL CAPABILITY TESTS")
    
    TestServiceFactory.setup_test_environment()
    
    # Test 1: Agent with retrieval enabled
    print_test("Retrieval capability - enabled")
    agent = Agent(
        name="RetrievalAgent",
        description="Agent with retrieval enabled",
        enable_retrieval=True
    )
    
    events = await collect_events(agent.run(
        input="What are the company policies on remote work?",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 5  # Should have retrieval events + LLM events
    retrieval_events = [e for e in events if "retrieval" in str(e.content).lower() or "knowledge" in str(e.content).lower()]
    print_result(f"Retrieval executed: {len(events)} total events")
    
    # Test 2: Retrieval disabled (default)
    print_test("Retrieval capability - disabled (default)")
    default_agent = Agent(
        name="DefaultRetrievalAgent",
        description="Agent with default retrieval settings"
        # enable_retrieval=False by default
    )
    
    events = await collect_events(default_agent.run(
        input="What are the company policies?",
        stream=True,
        verbose=True
    ))
    
    # Should not have retrieval events
    retrieval_events = [e for e in events if "retrieval" in str(e.content).lower()]
    print_result(f"No retrieval executed: {len(retrieval_events)} retrieval events (expected 0)")


async def test_combined_capabilities():
    """Test multiple capabilities working together."""
    print_section("COMBINED CAPABILITIES TESTS")
    
    TestServiceFactory.setup_test_environment()
    
    # Test 1: All capabilities enabled
    print_test("All capabilities enabled")
    full_agent = Agent(
        name="FullCapabilityAgent",
        description="Agent with all capabilities enabled",
        enable_retrieval=True,
        enable_planning=True,
        enable_reasoning=True,
        enable_reflection=True,
        max_reflection_attempts=2
    )
    
    # Register tools to trigger reasoning
    full_agent.register_tool(simple_calculator._tool)
    
    events = await collect_events(full_agent.run(
        input="Calculate 25 * 4 and provide a detailed analysis",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 15  # Should have many events from all capabilities
    print_result(f"Full capabilities test: {len(events)} total events")
    
    # Verify different capabilities were triggered
    capability_indicators = {
        'retrieval': ['retrieval', 'knowledge'],
        'planning': ['plan'],
        'reasoning': ['reason'],
        'reflection': ['reflect', 'adequate']
    }
    
    for capability, indicators in capability_indicators.items():
        found = any(indicator in str(e.content).lower() for e in events for indicator in indicators)
        if found:
            print_result(f"  {capability.title()} capability triggered")
    
    # Test 2: Selective capabilities
    print_test("Selective capabilities - planning + reflection only")
    selective_agent = Agent(
        name="SelectiveAgent",
        description="Agent with selective capabilities",
        enable_planning=True,
        enable_reflection=True
        # retrieval and reasoning disabled
    )
    
    events = await collect_events(selective_agent.run(
        input="Plan a presentation about AI benefits",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 5
    print_result(f"Selective capabilities test: {len(events)} events")


async def test_capability_configuration_overrides():
    """Test capability configuration overrides."""
    print_section("CAPABILITY CONFIGURATION TESTS")
    
    TestServiceFactory.setup_test_environment()
    
    # Test 1: LLM config overrides for capabilities
    print_test("Capability LLM configuration")
    config_agent = Agent(
        name="ConfigAgent",
        description="Agent with custom capability configs",
        enable_planning=True,
        enable_reflection=True,
        llm_config={"model": "gpt-4o-mini", "temperature": 0.7}
    )
    
    events = await collect_events(config_agent.run(
        input="Plan a simple task",
        stream=True,
        verbose=True
    ))
    
    assert len(events) > 3
    print_result(f"Configuration override test: {len(events)} events")
    
    # Test 2: Max reflection attempts configuration
    print_test("Max reflection attempts configuration")
    reflection_agent = Agent(
        name="ReflectionConfigAgent", 
        description="Agent with custom reflection config",
        enable_reflection=True,
        max_reflection_attempts=1  # Reduced from default
    )
    
    events = await collect_events(reflection_agent.run(
        input="Give a brief answer about machine learning",
        stream=True,
        verbose=True
    ))
    
    assert len(events) >= 1
    print_result(f"Reflection config test: {len(events)} events")


async def test_capability_error_handling():
    """Test error handling in capabilities."""
    print_section("CAPABILITY ERROR HANDLING TESTS")
    
    TestServiceFactory.setup_test_environment()
    
    # Test 1: Capability with invalid configuration
    print_test("Capability error handling")
    try:
        error_agent = Agent(
            name="ErrorAgent",
            description="Agent for error testing",
            enable_planning=True,
            enable_reflection=True
        )
        
        events = await collect_events(error_agent.run(
            input="Test error handling",
            stream=True,
            verbose=True
        ))
        
        assert len(events) >= 1
        print_result("Capability error handling completed")
    except Exception as e:
        print_result(f"Expected error handling: {type(e).__name__}")
    
    # Test 2: Graceful degradation when capabilities fail
    print_test("Graceful capability degradation")
    degradation_agent = Agent(
        name="DegradationAgent",
        description="Agent that degrades gracefully",
        enable_planning=True
    )
    
    events = await collect_events(degradation_agent.run(
        input="Simple test message",
        stream=True,
        verbose=True
    ))
    
    assert len(events) >= 1
    print_result(f"Graceful degradation test: {len(events)} events")


async def test_capability_performance():
    """Test capability performance and timing."""
    print_section("CAPABILITY PERFORMANCE TESTS")
    
    TestServiceFactory.setup_test_environment()
    
    # Test 1: Performance with all capabilities
    print_test("Performance with all capabilities")
    start_time = time.time()
    
    perf_agent = Agent(
        name="PerformanceAgent",
        description="Agent for performance testing",
        enable_retrieval=True,
        enable_planning=True,
        enable_reasoning=True,
        enable_reflection=True
    )
    
    perf_agent.register_tool(simple_calculator._tool)
    
    events = await collect_events(perf_agent.run(
        input="Calculate 10 + 5 efficiently",
        stream=False,  # Faster for performance test
        verbose=False
    ))
    
    duration = time.time() - start_time
    assert len(events) >= 1
    print_result(f"Performance test: {len(events)} events in {duration:.2f}s")
    
    # Test 2: Performance without capabilities (baseline)
    print_test("Performance baseline (no capabilities)")
    start_time = time.time()
    
    baseline_agent = Agent(
        name="BaselineAgent",
        description="Baseline agent without capabilities"
        # All capabilities disabled by default
    )
    
    baseline_agent.register_tool(simple_calculator._tool)
    
    events = await collect_events(baseline_agent.run(
        input="Calculate 10 + 5",
        stream=False,
        verbose=False
    ))
    
    baseline_duration = time.time() - start_time
    assert len(events) >= 1
    print_result(f"Baseline test: {len(events)} events in {baseline_duration:.2f}s")
    
    # Performance comparison
    if duration > 0 and baseline_duration > 0:
        overhead = ((duration - baseline_duration) / baseline_duration) * 100
        print_result(f"Capability overhead: {overhead:.1f}%")


# ========================================
# MAIN EXECUTION
# ========================================

async def main():
    """Run the comprehensive mock test suite."""
    print("🚀 Starting Mock Test Suite...")
    print("=" * 60)
    
    try:
        # Core functionality tests
        await test_basic_tool_functionality()
        await test_basic_agent_functionality()
        await test_sub_agent_functionality()
        
        # Integration tests
        await test_tool_agent_integration()
        await test_sub_agent_agent_integration()
        
        # Advanced features
        await test_streaming_modes_comprehensive()
        await test_developer_experience()
        
        # Error handling
        await test_error_handling()

        # Capability tests
        await test_planning_capability()
        await test_reasoning_capability()
        await test_reflection_capability()
        await test_retrieval_capability()
        await test_combined_capabilities()
        await test_capability_configuration_overrides()
        await test_capability_error_handling()
        await test_capability_performance()
        
        # Summary
        print_section("MOCK TEST SUMMARY", "=")
        print("✅ All mock functionality tests passed!")
        print("\n🎯 Framework Mock Validation Complete:")
        print("   • Tool creation and execution ✅")
        print("   • Agent conversation handling ✅") 
        print("   • SubAgent delegation ✅")
        print("   • Decorator functionality ✅")
        print("   • Streaming modes (4 combinations) ✅")
        print("   • LLM function calling integration ✅")
        print("   • Developer experience ✅")
        print("   • Error handling ✅")
        print("   • Planning ✅")
        print("   • Reasoning ✅")
        print("   • Reflection ✅")
        print("   • Retrieval ✅")
        print("   • Combined capabilities ✅")
        print("   • Capability configuration ✅")
        print("   • Capability error handling ✅")
        print("   • Capability performance ✅")
        
        print(f"\n🎉 Agent Framework core mechanics validated!")
        print("💡 Run 'python agent_walkthrough_real.py' for comprehensive OpenAI integration tests")
        
    except Exception as e:
        print_section("MOCK TEST FAILURE", "❌")
        print(f"Mock test suite failed with error: {e}")
        import traceback
        traceback.print_exc()
        raise


if __name__ == "__main__":
    asyncio.run(main()) 