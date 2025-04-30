import pytest
import asyncio
from typing import Any, Dict, List, Optional, Callable, Type, AsyncGenerator, Union, Tuple
from framework.base_agent import BaseAgent
from framework.llm_service import LLMService
from framework.models import HistoryMessage
from framework.call_tracker import CallTracker
from framework.enhanced_logger import get_logger, LogEventType
from framework.registry import agent_registry

# Mock LLM service for testing
class MockLLMService(LLMService):
    async def create_completion(self, messages, model=None, temperature=0.7, tools=None):
        return {
            "content": "Mock response",
            "tool_calls": []
        }
    
    async def create_stream(self, messages, model=None, temperature=0.7, tools=None):
        async def mock_stream():
            yield {"choices": [{"delta": {"content": "Mock stream response"}}]}
        return mock_stream()

# Mock tool for testing
async def mock_tool(arg1: str, conversation_id: str = None) -> str:
    return f"Tool result for {arg1}"

@pytest.fixture
def mock_llm_service():
    return MockLLMService()

# Use the agent decorator to properly register the test agents
from framework.decorators import agent

@agent(name="parent_agent")
class ParentTestAgent(BaseAgent):
    pass

@agent(name="child_agent")
class ChildTestAgent(BaseAgent):
    pass

@pytest.fixture
def parent_agent(mock_llm_service):
    agent = ParentTestAgent("parent_agent", mock_llm_service)
    agent.register_tool(mock_tool, name="mock_tool")
    return agent

@pytest.fixture
def child_agent(mock_llm_service):
    agent = ChildTestAgent("child_agent", mock_llm_service)
    agent.register_tool(mock_tool, name="mock_tool")
    return agent

@pytest.mark.asyncio
async def test_sub_agent_call_tracking(parent_agent, child_agent):
    # No need to manually register - the decorator handles it
    # Test parameters
    conversation_id = "test_conv_123"
    message_id = "test_msg_456"
    parent_call_id = "test_call_789"
    
    # Make a call to the child agent
    response = await parent_agent.call_agent(
        agent_name="child_agent",
        message="Test message",
        conversation_id=conversation_id,
        parent_call_id=parent_call_id
    )
    
    # Verify the call was tracked
    assert parent_agent.call_tracker.active_calls
    assert len(parent_agent.call_tracker.active_calls) == 1
    
    # Get the tracked call
    call_id = list(parent_agent.call_tracker.active_calls.keys())[0]
    tracked_call = parent_agent.call_tracker.active_calls[call_id]
    
    # Verify call properties
    assert tracked_call["agent_name"] == "child_agent"
    assert tracked_call["parent_id"] == parent_call_id
    assert tracked_call["conversation_id"] == parent_agent.call_tracker.conversation_id
    assert tracked_call["status"] == "completed"
    assert tracked_call["error"] is None

@pytest.mark.asyncio
async def test_tool_call_tracking(parent_agent):
    # Test parameters
    conversation_id = "test_conv_123"
    message_id = "test_msg_456"
    
    # Make a tool call
    response = await parent_agent.call_tool(
        "mock_tool",
        conversation_id=conversation_id,
        arg1="test"
    )
    
    # Verify the tool call was tracked
    assert parent_agent.call_tracker.active_calls
    assert len(parent_agent.call_tracker.active_calls) == 1
    
    # Get the tracked call
    call_id = list(parent_agent.call_tracker.active_calls.keys())[0]
    tracked_call = parent_agent.call_tracker.active_calls[call_id]
    
    # Verify call properties
    assert tracked_call["agent_name"] == "parent_agent"
    assert tracked_call["conversation_id"] == parent_agent.call_tracker.conversation_id
    assert tracked_call["status"] == "completed"
    assert tracked_call["error"] is None
    assert len(tracked_call["tool_results"]) == 1
    assert tracked_call["tool_results"][0].name == "mock_tool"

@pytest.mark.asyncio
async def test_error_handling(parent_agent, child_agent):
    # No need to manually register - the decorator handles it
    # Test parameters
    conversation_id = "test_conv_123"
    message_id = "test_msg_456"
    
    # Make a call to a non-existent agent
    response = await parent_agent.call_agent(
        agent_name="non_existent_agent",
        message="Test message",
        conversation_id=conversation_id
    )
    
    # Verify error was tracked
    assert parent_agent.call_tracker.active_calls
    assert len(parent_agent.call_tracker.active_calls) == 1
    
    # Get the tracked call
    call_id = list(parent_agent.call_tracker.active_calls.keys())[0]
    tracked_call = parent_agent.call_tracker.active_calls[call_id]
    
    # Verify error properties
    assert tracked_call["status"] == "error"
    assert tracked_call["error"] is not None
    assert "not found" in tracked_call["error"].lower() 