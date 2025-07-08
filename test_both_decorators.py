#!/usr/bin/env python3
"""
Test both @agent and @sub_agent decorators.
"""

import sys
import os

# Add current directory to Python path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.decorators import agent, sub_agent
from framework.streaming.enhanced_logger import get_logger

logger = get_logger()


# === Test Classes ===

@agent(
    name="TestMasterAgent",
    description="Test master agent",
    enable_planning=True,
    enable_retrieval=True
)
class TestMasterAgent(Agent):
    """Test master agent."""
    pass


@sub_agent(
    name="TestSubAgent",
    description="Test sub-agent",
    master_agents=["TestMasterAgent"]
)
class TestSubAgent(SubAgent):
    """Test sub-agent."""
    pass


# === Tests ===

def test_agent_decorator():
    """Test @agent decorator functionality."""
    
    print("=== Testing @agent Decorator ===")
    
    # Check that decorated class has configuration
    assert hasattr(TestMasterAgent, '_agent_config'), "TestMasterAgent should have _agent_config"
    
    # Check configuration values
    config = TestMasterAgent._agent_config
    assert config['name'] == 'TestMasterAgent', f"Expected 'TestMasterAgent', got {config['name']}"
    assert config['description'] == 'Test master agent', f"Expected 'Test master agent', got {config['description']}"
    assert config['agent_type'] == 'agent', f"Expected 'agent', got {config['agent_type']}"
    assert config['enable_planning'] is True, f"Expected True, got {config['enable_planning']}"
    assert config['enable_retrieval'] is True, f"Expected True, got {config['enable_retrieval']}"
    
    # Should not have sub-agent registration
    assert not hasattr(TestMasterAgent, '_sub_agent_registration'), "TestMasterAgent should not have _sub_agent_registration"
    
    print("✅ @agent decorator works correctly")


def test_sub_agent_decorator():
    """Test @sub_agent decorator functionality."""
    
    print("\n=== Testing @sub_agent Decorator ===")
    
    # Check that decorated class has configuration
    assert hasattr(TestSubAgent, '_agent_config'), "TestSubAgent should have _agent_config"
    assert hasattr(TestSubAgent, '_sub_agent_registration'), "TestSubAgent should have _sub_agent_registration"
    
    # Check configuration values
    config = TestSubAgent._agent_config
    assert config['name'] == 'TestSubAgent', f"Expected 'TestSubAgent', got {config['name']}"
    assert config['description'] == 'Test sub-agent', f"Expected 'Test sub-agent', got {config['description']}"
    assert config['agent_type'] == 'sub_agent', f"Expected 'sub_agent', got {config['agent_type']}"
    
    # Check registration info
    registration = TestSubAgent._sub_agent_registration
    assert registration['registration_type'] == 'sub_agent', f"Expected 'sub_agent', got {registration['registration_type']}"
    assert registration['auto_register'] is True, f"Expected True, got {registration['auto_register']}"
    assert registration['target_master_agent_names'] == ['TestMasterAgent'], f"Expected ['TestMasterAgent'], got {registration['target_master_agent_names']}"
    
    print("✅ @sub_agent decorator works correctly")


def test_decorator_validation():
    """Test that decorators validate inheritance properly."""
    
    print("\n=== Testing Decorator Validation ===")
    
    from framework.decorators.agent import InvalidAgentDefinitionError
    from framework.decorators.sub_agent import InvalidAgentDefinitionError as SubAgentInvalidAgentDefinitionError
    
    # Test that @agent rejects SubAgent classes
    try:
        @agent(name="InvalidAgent")
        class InvalidAgent(SubAgent):  # Should fail
            pass
        assert False, "Should have raised InvalidAgentDefinitionError"
    except InvalidAgentDefinitionError as e:
        print(f"✅ @agent correctly rejected SubAgent: {e}")
    
    # Test that @sub_agent rejects Agent classes
    try:
        @sub_agent(name="InvalidSubAgent")
        class InvalidSubAgent(Agent):  # Should fail
            pass
        assert False, "Should have raised InvalidAgentDefinitionError"
    except SubAgentInvalidAgentDefinitionError as e:
        print(f"✅ @sub_agent correctly rejected Agent: {e}")


def test_instantiation():
    """Test that decorated classes can be instantiated."""
    
    print("\n=== Testing Instantiation ===")
    
    # Test agent instantiation
    master_agent = TestMasterAgent()
    assert master_agent.name == 'TestMasterAgent', f"Expected 'TestMasterAgent', got {master_agent.name}"
    assert master_agent.description == 'Test master agent', f"Expected 'Test master agent', got {master_agent.description}"
    print("✅ TestMasterAgent instantiated correctly")
    
    # Test sub-agent instantiation
    sub_agent = TestSubAgent()
    assert sub_agent.name == 'TestSubAgent', f"Expected 'TestSubAgent', got {sub_agent.name}"
    assert sub_agent.description == 'Test sub-agent', f"Expected 'Test sub-agent', got {sub_agent.description}"
    assert hasattr(sub_agent, 'tool_schema'), "TestSubAgent should have tool_schema"
    print("✅ TestSubAgent instantiated correctly")


def main():
    """Run all tests."""
    
    print("🧪 Testing Both Decorators")
    print("=" * 50)
    
    try:
        test_agent_decorator()
        test_sub_agent_decorator()
        test_decorator_validation()
        test_instantiation()
        
        print("\n" + "=" * 50)
        print("✅ All tests passed! Both decorators work correctly.")
        print("\nKey Features Verified:")
        print("✓ @agent decorator for regular agents")
        print("✓ @sub_agent decorator for sub-agents")
        print("✓ Proper inheritance validation")
        print("✓ Configuration storage")
        print("✓ Auto-registration for sub-agents")
        print("✓ Tool schema generation for sub-agents")
        
    except Exception as e:
        print(f"\n❌ Test failed: {e}")
        import traceback
        traceback.print_exc()
        return 1
    
    return 0


if __name__ == "__main__":
    exit(main()) 