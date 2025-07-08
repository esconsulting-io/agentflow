"""
Test the @sub_agent decorator and registration system.
"""

import pytest
import asyncio
from typing import AsyncIterator

from framework.agents.sub_agent import SubAgent
from framework.agents.agent import Agent
from framework.decorators.sub_agent import sub_agent, is_sub_agent_class, get_sub_agent_config
from framework.models.executable import Event, ExecutionContext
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
    
    async def _do(self, input: str, context: ExecutionContext, **kwargs) -> AsyncIterator[Event]:
        yield Event.delta(
            call_id=context.call_id,
            content=f"Test research: {input}"
        )


@sub_agent(
    name="TestCalculatorAgent",
    description="Test calculator agent"
)
class TestCalculatorAgent(SubAgent):
    """Test calculator agent."""
    
    async def _do(self, input: str, context: ExecutionContext, **kwargs) -> AsyncIterator[Event]:
        yield Event.delta(
            call_id=context.call_id,
            content=f"Test calculation: {input}"
        )


class TestUndecoratedAgent(SubAgent):
    """Test undecorated sub-agent."""
    
    def __init__(self):
        super().__init__(
            name="TestUndecoratedAgent",
            description="Test undecorated agent"
        )
    
    async def _do(self, input: str, context: ExecutionContext, **kwargs) -> AsyncIterator[Event]:
        yield Event.delta(
            call_id=context.call_id,
            content=f"Test undecorated: {input}"
        )


class TestMasterAgent(Agent):
    """Test master agent."""
    
    def __init__(self):
        super().__init__(
            name="TestMasterAgent",
            description="Test master agent"
        )
    
    async def _do(self, input: str, context: ExecutionContext, **kwargs) -> AsyncIterator[Event]:
        yield Event.delta(
            call_id=context.call_id,
            content=f"Test master: {input}"
        )


# === Tests ===

def test_sub_agent_decorator_basic():
    """Test basic @sub_agent decorator functionality."""
    
    # Check that decorated class has configuration
    assert hasattr(TestResearchAgent, '_agent_config')
    assert hasattr(TestResearchAgent, '_sub_agent_registration')
    
    # Check configuration values
    config = get_sub_agent_config(TestResearchAgent)
    assert config['name'] == 'TestResearchAgent'
    assert config['description'] == 'Test research agent'
    assert config['agent_type'] == 'sub_agent'
    assert config['master_agents'] == ['TestMasterAgent']
    
    # Check registration info
    registration = TestResearchAgent._sub_agent_registration
    assert registration['registration_type'] == 'sub_agent'
    assert registration['auto_register'] is True
    assert registration['target_master_agent_names'] == ['TestMasterAgent']


def test_sub_agent_decorator_without_auto_registration():
    """Test @sub_agent decorator without auto-registration."""
    
    # Check that decorated class has configuration
    assert hasattr(TestCalculatorAgent, '_agent_config')
    
    # Check configuration values
    config = get_sub_agent_config(TestCalculatorAgent)
    assert config['name'] == 'TestCalculatorAgent'
    assert config['description'] == 'Test calculator agent'
    assert config['agent_type'] == 'sub_agent'
    assert config['master_agents'] == []  # No auto-registration
    
    # Should not have registration info since no master_agents specified
    assert not hasattr(TestCalculatorAgent, '_sub_agent_registration')


def test_undecorated_sub_agent():
    """Test undecorated SubAgent class."""
    
    # Should not have decorator attributes
    assert not hasattr(TestUndecoratedAgent, '_agent_config')
    assert not hasattr(TestUndecoratedAgent, '_sub_agent_registration')
    
    # But should auto-configure when instantiated
    agent = TestUndecoratedAgent()
    assert hasattr(agent, '_agent_config')
    assert agent._agent_config['name'] == 'TestUndecoratedAgent'
    assert agent._agent_config['auto_configured'] is True


def test_is_sub_agent_class():
    """Test is_sub_agent_class utility function."""
    
    from framework.decorators.sub_agent import is_sub_agent_class
    
    # Decorated classes should be identified
    assert is_sub_agent_class(TestResearchAgent) is True
    assert is_sub_agent_class(TestCalculatorAgent) is True
    
    # Undecorated classes should not be identified
    assert is_sub_agent_class(TestUndecoratedAgent) is False
    
    # Regular classes should not be identified
    assert is_sub_agent_class(TestMasterAgent) is False


def test_sub_agent_tool_schema():
    """Test that SubAgent instances have tool schema."""
    
    # Decorated sub-agent
    research_agent = TestResearchAgent()
    assert hasattr(research_agent, 'tool_schema')
    assert research_agent.tool_schema is not None
    
    # Undecorated sub-agent
    undecorated_agent = TestUndecoratedAgent()
    assert hasattr(undecorated_agent, 'tool_schema')
    assert undecorated_agent.tool_schema is not None
    
    # Both should have tool definitions
    assert hasattr(research_agent, 'get_tool_definition')
    assert hasattr(undecorated_agent, 'get_tool_definition')
    
    research_tool_def = research_agent.get_tool_definition()
    undecorated_tool_def = undecorated_agent.get_tool_definition()
    
    assert research_tool_def['function']['name'] == 'TestResearchAgent'
    assert undecorated_tool_def['function']['name'] == 'TestUndecoratedAgent'


def test_agent_registration():
    """Test that agents can register sub-agents."""
    
    master_agent = TestMasterAgent()
    
    # Register decorated sub-agent
    research_agent = TestResearchAgent()
    master_agent.register_sub_agent(research_agent)
    
    # Register undecorated sub-agent
    undecorated_agent = TestUndecoratedAgent()
    master_agent.register_sub_agent(undecorated_agent)
    
    # Check that both are registered
    sub_agents = master_agent.list_sub_agents()
    assert 'TestResearchAgent' in sub_agents
    assert 'TestUndecoratedAgent' in sub_agents
    
    # Check that both are available as tools
    tools = master_agent.get_tools()
    tool_names = [tool.name for tool in tools]
    assert 'TestResearchAgent' in tool_names
    assert 'TestUndecoratedAgent' in tool_names


@pytest.mark.asyncio
async def test_sub_agent_execution():
    """Test that sub-agents can execute properly."""
    
    # Test decorated sub-agent
    research_agent = TestResearchAgent()
    context = ExecutionContext(
        call_id="test_call",
        parent_call_id=None,
        root_call_id="test_call",
        stream=True,
        verbose=True,
        conversation_id="test",
        message_id="test"
    )
    
    events = []
    async for event in research_agent.run(
        input="test research query",
        call_id="test_call",
        stream=True,
        verbose=True
    ):
        events.append(event)
    
    # Should have at least one delta event
    assert len(events) > 0
    assert any(event.type == "delta" for event in events)
    
    # Test undecorated sub-agent
    undecorated_agent = TestUndecoratedAgent()
    events = []
    async for event in undecorated_agent.run(
        input="test undecorated query",
        call_id="test_call",
        stream=True,
        verbose=True
    ):
        events.append(event)
    
    # Should have at least one delta event
    assert len(events) > 0
    assert any(event.type == "delta" for event in events)


def test_decorator_validation():
    """Test that decorator validates inheritance properly."""
    
    from framework.decorators.sub_agent import InvalidAgentDefinitionError
    
    # Test that decorating a non-SubAgent class raises error
    with pytest.raises(InvalidAgentDefinitionError):
        @sub_agent(name="InvalidAgent")
        class InvalidAgent(Agent):  # Should inherit from SubAgent
            pass


if __name__ == "__main__":
    # Run tests
    pytest.main([__file__, "-v"]) 