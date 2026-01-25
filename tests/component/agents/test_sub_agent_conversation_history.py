"""
Test sub-agent conversation history persistence and retrieval.

This test verifies that sub-agents can store and reuse their conversation history
across multiple calls within the same conversation_id.

NOTE: This test is skipped because InMemoryConversationStore has been removed.
"""

import pytest

# Skip all tests - InMemoryConversationStore has been removed
pytestmark = [
    pytest.mark.core,
    pytest.mark.slow,
    pytest.mark.sub_agents,
    pytest.mark.skip(reason="InMemoryConversationStore has been removed"),
]

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.decorators.sub_agent import sub_agent
from framework.services import ServiceRegistry


@sub_agent(name="MemoryTestSubAgent", description="Sub-agent for testing conversation history")
class MemoryTestSubAgent(SubAgent):
    """Simple sub-agent that echoes back what it remembers."""

    async def _do(self, input: str, context, **kwargs):
        # Call parent to handle store operations and conversation loop
        async for event in super()._do(input, context, **kwargs):
            yield event


@pytest.fixture
def setup_conversation_store():
    """Setup ConversationStore for testing."""
    store = InMemoryConversationStore()
    ServiceRegistry.register("conversation_store", store)
    yield store
    # Cleanup
    if ServiceRegistry.has("conversation_store"):
        ServiceRegistry.clear()


@pytest.mark.asyncio
async def test_sub_agent_conversation_history_persistence(setup_conversation_store):
    """Test that sub-agent stores and reuses conversation history across calls."""
    store = setup_conversation_store

    # Create a master agent and sub-agent
    master_agent = Agent(name="TestMasterAgent")
    sub_agent = MemoryTestSubAgent()

    # Register sub-agent with master agent
    master_agent.register_sub_agent(sub_agent)

    # Conversation ID for this test
    conversation_id = "test_conv_123"

    # First call to sub-agent
    first_response = []
    async for event in sub_agent.execute_as_tool(
        message="Hello, my name is Alice. Remember this!",
        conversation_id=conversation_id,
        verbose=True,
    ):
        first_response.append(event)

    # Verify store has data
    thread_key = f"{conversation_id}::{sub_agent.identifier}"
    stored_messages = store.load_messages(thread_key)
    assert len(stored_messages) >= 2  # At least user + assistant messages

    # Verify user message was stored
    user_messages = [msg for msg in stored_messages if msg.get("role") == "user"]
    assert len(user_messages) >= 1
    assert "Alice" in user_messages[0]["content"]

    # Second call to same sub-agent in same conversation
    second_response = []
    async for event in sub_agent.execute_as_tool(
        message="What's my name?", conversation_id=conversation_id, verbose=True
    ):
        second_response.append(event)

    # Verify store now has more messages (history accumulated)
    updated_messages = store.load_messages(thread_key)
    assert len(updated_messages) > len(stored_messages)

    # Verify both interactions are stored
    all_user_messages = [msg for msg in updated_messages if msg.get("role") == "user"]
    assert len(all_user_messages) >= 2
    assert any("Alice" in msg["content"] for msg in all_user_messages)
    assert any("What's my name" in msg["content"] for msg in all_user_messages)


@pytest.mark.asyncio
async def test_sub_agent_conversation_history_reset(setup_conversation_store):
    """Test that reset_conversation_history clears sub-agent memory."""
    store = setup_conversation_store

    # Create sub-agent
    sub_agent = MemoryTestSubAgent()
    conversation_id = "test_conv_reset_456"

    # First call - establish some history
    async for _event in sub_agent.execute_as_tool(
        message="Remember: the secret code is 12345", conversation_id=conversation_id
    ):
        pass

    # Verify history exists
    thread_key = f"{conversation_id}::{sub_agent.identifier}"
    stored_messages = store.load_messages(thread_key)
    assert len(stored_messages) >= 2

    # Second call with reset flag
    async for _event in sub_agent.execute_as_tool(
        message="What was the secret code?",
        conversation_id=conversation_id,
        reset_conversation_history=True,
    ):
        pass

    # Verify history was reset and only contains the new interaction
    reset_messages = store.load_messages(thread_key)
    # Should only have the new user message + assistant response
    user_messages = [msg for msg in reset_messages if msg.get("role") == "user"]
    assert len(user_messages) == 1
    assert "What was the secret code" in user_messages[0]["content"]
    assert not any("12345" in msg.get("content", "") for msg in reset_messages)


@pytest.mark.asyncio
async def test_sub_agent_conversation_isolation(setup_conversation_store):
    """Test that different conversation_ids have isolated history."""
    store = setup_conversation_store

    sub_agent = MemoryTestSubAgent()

    # First conversation
    conv1_id = "conv_isolation_1"
    async for _event in sub_agent.execute_as_tool(message="I like pizza", conversation_id=conv1_id):
        pass

    # Second conversation (different ID)
    conv2_id = "conv_isolation_2"
    async for _event in sub_agent.execute_as_tool(message="I like burgers", conversation_id=conv2_id):
        pass

    # Verify conversations are isolated
    thread1_key = f"{conv1_id}::{sub_agent.identifier}"
    thread2_key = f"{conv2_id}::{sub_agent.identifier}"

    messages1 = store.load_messages(thread1_key)
    messages2 = store.load_messages(thread2_key)

    # Each should only contain their own conversation
    conv1_content = " ".join(msg.get("content", "") for msg in messages1)
    conv2_content = " ".join(msg.get("content", "") for msg in messages2)

    assert "pizza" in conv1_content
    assert "pizza" not in conv2_content
    assert "burgers" in conv2_content
    assert "burgers" not in conv1_content


# Removed per product decision: pruning thresholds for sub-agents are not enforced in tests
