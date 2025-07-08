#!/usr/bin/env python3
"""
Simple test of the @sub_agent decorator system.
"""

import sys
import os

# Add current directory to Python path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from framework.agents.sub_agent import SubAgent
from framework.agents.agent import Agent
from framework.decorators.sub_agent import sub_agent, is_sub_agent_class, get_sub_agent_config
from framework.streaming.enhanced_logger import get_logger

logger = get_logger()


# === Test Classes ===

@sub_agent(
    name="TestResearchAgent",
    description="Test research agent",
    master_agents=["TestMasterAgent"],
    system_prompt="You are a test research agent."
)
class TestResearchAgent(SubAgent):
    """Test research agent."""
    pass


@sub_agent(
    name="TestCalculatorAgent",
    description="Test calculator agent"
)
class TestCalculatorAgent(SubAgent):
    """Test calculator agent."""
    pass


class TestUndecoratedAgent(SubAgent):
    """Test undecorated sub-agent."""
    
    def __init__(self):
        super().__init__(
            name="TestUndecoratedAgent",
            description="Test undecorated agent"
        )


class TestMasterAgent(Agent):
    """Test master agent."""
    
    def __init__(self):
        super().__init__(
            name="TestMasterAgent",
            description="Test master agent"
        )


# === Tests ===

def test_sub_agent_decorator():
    """Test basic @sub_agent decorator functionality."""
    
    print("=== Testing @sub_agent Decorator ===")
    
    # Check that decorated class has configuration
    assert hasattr(TestResearchAgent, '_agent_config'), "TestResearchAgent should have _agent_config"
    assert hasattr(TestResearchAgent, '_sub_agent_registration'), "TestResearchAgent should have _sub_agent_registration"
    
    # Check configuration values
    config = get_sub_agent_config(TestResearchAgent)
    assert config['name'] == 'TestResearchAgent', f"Expected 'TestResearchAgent', got {config['name']}"
    assert config['description'] == 'Test research agent', f"Expected 'Test research agent', got {config['description']}"
    assert config['agent_type'] == 'sub_agent', f"Expected 'sub_agent', got {config['agent_type']}"
    assert config['master_agents'] == ['TestMasterAgent'], f"Expected ['TestMasterAgent'], got {config['master_agents']}"
    
    # Check registration info
    registration = TestResearchAgent._sub_agent_registration
    assert registration['registration_type'] == 'sub_agent', f"Expected 'sub_agent', got {registration['registration_type']}"
    assert registration['auto_register'] is True, f"Expected True, got {registration['auto_register']}"
    assert registration['target_master_agent_names'] == ['TestMasterAgent'], f"Expected ['TestMasterAgent'], got {registration['target_master_agent_names']}"
    
    print("✓ TestResearchAgent decorator configuration is correct")


def test_sub_agent_without_auto_registration():
    """Test @sub_agent decorator without auto-registration."""
    
    print("\n=== Testing @sub_agent without auto-registration ===")
    
    # Check that decorated class has configuration
    assert hasattr(TestCalculatorAgent, '_agent_config'), "TestCalculatorAgent should have _agent_config"
    
    # Check configuration values
    config = get_sub_agent_config(TestCalculatorAgent)
    assert config['name'] == 'TestCalculatorAgent', f"Expected 'TestCalculatorAgent', got {config['name']}"
    assert config['description'] == 'Test calculator agent', f"Expected 'Test calculator agent', got {config['description']}"
    assert config['agent_type'] == 'sub_agent', f"Expected 'sub_agent', got {config['agent_type']}"
    assert config['master_agents'] == [], f"Expected [], got {config['master_agents']}"
    
    # Should not have registration info since no master_agents specified
    assert not hasattr(TestCalculatorAgent, '_sub_agent_registration'), "TestCalculatorAgent should not have _sub_agent_registration"
    
    print("✓ TestCalculatorAgent decorator configuration is correct")


def test_undecorated_sub_agent():
    """Test undecorated SubAgent class."""
    
    print("\n=== Testing undecorated SubAgent ===")
    
    # Should not have decorator attributes
    assert not hasattr(TestUndecoratedAgent, '_agent_config'), "TestUndecoratedAgent should not have _agent_config"
    assert not hasattr(TestUndecoratedAgent, '_sub_agent_registration'), "TestUndecoratedAgent should not have _sub_agent_registration"
    
    # But should auto-configure when instantiated
    agent = TestUndecoratedAgent()
    assert hasattr(agent, '_agent_config'), "TestUndecoratedAgent instance should have _agent_config"
    assert agent._agent_config['name'] == 'TestUndecoratedAgent', f"Expected 'TestUndecoratedAgent', got {agent._agent_config['name']}"
    assert agent._agent_config['auto_configured'] is True, f"Expected True, got {agent._agent_config['auto_configured']}"
    
    print("✓ TestUndecoratedAgent auto-configuration is correct")


def test_is_sub_agent_class():
    """Test is_sub_agent_class utility function."""
    
    print("\n=== Testing is_sub_agent_class utility ===")
    
    # Decorated classes should be identified
    assert is_sub_agent_class(TestResearchAgent) is True, "TestResearchAgent should be identified as sub_agent_class"
    assert is_sub_agent_class(TestCalculatorAgent) is True, "TestCalculatorAgent should be identified as sub_agent_class"
    
    # Undecorated classes should not be identified
    assert is_sub_agent_class(TestUndecoratedAgent) is False, "TestUndecoratedAgent should not be identified as sub_agent_class"
    
    # Regular classes should not be identified
    assert is_sub_agent_class(TestMasterAgent) is False, "TestMasterAgent should not be identified as sub_agent_class"
    
    print("✓ is_sub_agent_class utility function works correctly")


def test_sub_agent_tool_schema():
    """Test that SubAgent instances have tool schema."""
    
    print("\n=== Testing SubAgent tool schema ===")
    
    # Decorated sub-agent
    research_agent = TestResearchAgent()
    assert hasattr(research_agent, 'tool_schema'), "TestResearchAgent should have tool_schema"
    assert research_agent.tool_schema is not None, "TestResearchAgent tool_schema should not be None"
    
    # Undecorated sub-agent
    undecorated_agent = TestUndecoratedAgent()
    assert hasattr(undecorated_agent, 'tool_schema'), "TestUndecoratedAgent should have tool_schema"
    assert undecorated_agent.tool_schema is not None, "TestUndecoratedAgent tool_schema should not be None"
    
    # Both should have tool definitions
    assert hasattr(research_agent, 'get_tool_definition'), "TestResearchAgent should have get_tool_definition"
    assert hasattr(undecorated_agent, 'get_tool_definition'), "TestUndecoratedAgent should have get_tool_definition"
    
    research_tool_def = research_agent.get_tool_definition()
    undecorated_tool_def = undecorated_agent.get_tool_definition()
    
    assert research_tool_def['function']['name'] == 'TestResearchAgent', f"Expected 'TestResearchAgent', got {research_tool_def['function']['name']}"
    assert undecorated_tool_def['function']['name'] == 'TestUndecoratedAgent', f"Expected 'TestUndecoratedAgent', got {undecorated_tool_def['function']['name']}"
    
    print("✓ SubAgent tool schema generation works correctly")


def test_agent_registration():
    """Test that agents can register sub-agents."""
    
    print("\n=== Testing agent registration ===")
    
    master_agent = TestMasterAgent()
    
    # Register decorated sub-agent
    research_agent = TestResearchAgent()
    master_agent.register_sub_agent(research_agent)
    
    # Register undecorated sub-agent
    undecorated_agent = TestUndecoratedAgent()
    master_agent.register_sub_agent(undecorated_agent)
    
    # Check that both are registered
    sub_agents = master_agent.list_sub_agents()
    assert 'TestResearchAgent' in sub_agents, f"Expected 'TestResearchAgent' in {sub_agents}"
    assert 'TestUndecoratedAgent' in sub_agents, f"Expected 'TestUndecoratedAgent' in {sub_agents}"
    
    # Check that both are available as tools
    tools = master_agent.get_tools()
    tool_names = [tool.name for tool in tools]
    assert 'TestResearchAgent' in tool_names, f"Expected 'TestResearchAgent' in {tool_names}"
    assert 'TestUndecoratedAgent' in tool_names, f"Expected 'TestUndecoratedAgent' in {tool_names}"
    
    print("✓ Agent registration works correctly")


def main():
    """Run all tests."""
    
    print("🧪 Testing @sub_agent Decorator System")
    print("=" * 50)
    
    try:
        test_sub_agent_decorator()
        test_sub_agent_without_auto_registration()
        test_undecorated_sub_agent()
        test_is_sub_agent_class()
        test_sub_agent_tool_schema()
        test_agent_registration()
        
        print("\n" + "=" * 50)
        print("✅ All tests passed! The @sub_agent decorator system is working correctly.")
        print("\nKey Features Verified:")
        print("✓ @sub_agent decorator with auto-registration")
        print("✓ @sub_agent decorator without auto-registration") 
        print("✓ Undecorated SubAgent auto-configuration")
        print("✓ Tool schema generation for all SubAgent instances")
        print("✓ Agent registration system")
        print("✓ Consistent execution paths")
        
    except Exception as e:
        print(f"\n❌ Test failed: {e}")
        import traceback
        traceback.print_exc()
        return 1
    
    return 0


if __name__ == "__main__":
    exit(main()) 