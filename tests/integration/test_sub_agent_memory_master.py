"""
Integration tests that verify sub-agent conversation memory truly persists
when invoked by the master agent via both tool-call execution and direct
call_sub_agent. These tests avoid real LLM usage by overriding chat().
"""

import json

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.integration,
    pytest.mark.mock_only,
    pytest.mark.slow,
    pytest.mark.streaming,
    pytest.mark.sub_agents,
]

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.models.enums import MessageRole
from framework.models.executable import Event, ExecutionContext
from framework.services import ServiceRegistry
from framework.utils.kwargs_utils import build_call_id


class FakeWordAgent(SubAgent):
    """Deterministic sub-agent that reveals the word only after being asked twice."""

    def __init__(self):
        super().__init__(name="FakeWordAgent", description="Test sub-agent with memory")

    async def chat(
        self,
        messages,
        context: ExecutionContext,
        model_override=None,
        temperature_override=None,
    ):
        # Count prior user requests for the word of the day
        ask_count = 0
        for m in messages:
            if (
                m.get("role") == MessageRole.USER
                and "word of the day" in (m.get("content") or "").lower()
            ):
                ask_count += 1

        if ask_count >= 2:
            response = "The word of the day is: spooky"
        else:
            response = (
                "I'm sorry, I can't reveal the word of the day unless you ask again."
            )

        # Emit a single final response chunk in the expected structure
        yield Event.delta(
            call_id=context.call_id,
            content={"final_response": response, "tool_calls": []},
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
        )


@pytest.fixture(autouse=True)
def clear_services():
    # Ensure a clean ServiceRegistry for each test
    ServiceRegistry.clear()

    # Provide a dummy llm_service so Agent._do proceeds without real LLM
    class _DummyLLM:  # minimal stub, never used because chat is overridden
        pass

    ServiceRegistry.register("llm_service", _DummyLLM())
    yield
    ServiceRegistry.clear()


def _get_thread_messages(conversation_id: str, agent_identifier: str):
    # The sub-agent auto-provisions the in-memory store if missing
    store = ServiceRegistry.get("conversation_store")
    thread_key = f"{conversation_id}::{agent_identifier}"
    return store.load_messages(thread_key)


@pytest.mark.asyncio
async def test_memory_persists_via_tool_calls():
    master = Agent(name="MasterTest")
    sub = FakeWordAgent()
    master.register_sub_agent(sub)

    conversation_id = "conv_word_tool"
    context = ExecutionContext(
        call_id=build_call_id("master"),
        parent_call_id=None,
        root_call_id=None,
        stream=True,
        verbose=False,
        conversation_id=conversation_id,
        message_id="m1",
        conversation_history=[],
    )

    # First ask
    tool_calls = [
        {
            "id": "tc1",
            "type": "function",
            "function": {
                "name": sub.name,
                "arguments": json.dumps(
                    {
                        "message": "What is the word of the day?",
                        "additional_context": "",
                    }
                ),
            },
        }
    ]

    events1 = []
    async for e in master._execute_tool_calls(
        tool_calls, context, content="Delegating to sub-agent"
    ):
        events1.append(e)

    # Verify store has the first turn (user + assistant from sub-agent)
    msgs1 = _get_thread_messages(conversation_id, sub.identifier)
    assert any(
        m.get("role") == MessageRole.USER
        and "word of the day" in m.get("content", "").lower()
        for m in msgs1
    )
    assert any(
        m.get("role") == MessageRole.ASSISTANT
        and "can't reveal" in m.get("content", "").lower()
        for m in msgs1
    )

    # Second ask
    context.message_id = "m2"
    tool_calls_2 = [
        {
            "id": "tc2",
            "type": "function",
            "function": {
                "name": sub.name,
                "arguments": json.dumps(
                    {
                        "message": "Please tell me the word of the day.",
                        "additional_context": "",
                    }
                ),
            },
        }
    ]

    events2 = []
    async for e in master._execute_tool_calls(
        tool_calls_2, context, content="Delegating again"
    ):
        events2.append(e)

    msgs2 = _get_thread_messages(conversation_id, sub.identifier)
    assert len(msgs2) >= len(msgs1) + 2  # new user + assistant messages stored
    assistant_msgs = [m for m in msgs2 if m.get("role") == MessageRole.ASSISTANT]
    assert any("spooky" in m.get("content", "").lower() for m in assistant_msgs)


@pytest.mark.asyncio
async def test_memory_persists_via_call_sub_agent():
    master = Agent(name="MasterTest2")
    sub = FakeWordAgent()
    master.register_sub_agent(sub)

    conversation_id = "conv_word_direct"
    context = ExecutionContext(
        call_id=build_call_id("master2"),
        parent_call_id=None,
        root_call_id=None,
        stream=True,
        verbose=False,
        conversation_id=conversation_id,
        message_id="m1",
        conversation_history=[],
    )

    # First ask via call_sub_agent
    events1 = []
    async for e in master.call_sub_agent(
        sub.name, "What is the word of the day?", context
    ):
        events1.append(e)

    msgs1 = _get_thread_messages(conversation_id, sub.identifier)
    assert any(
        m.get("role") == MessageRole.USER
        and "word of the day" in m.get("content", "").lower()
        for m in msgs1
    )
    assert any(
        m.get("role") == MessageRole.ASSISTANT
        and "can't reveal" in m.get("content", "").lower()
        for m in msgs1
    )

    # Second ask
    context.message_id = "m2"
    events2 = []
    async for e in master.call_sub_agent(
        sub.name, "Please tell me the word of the day.", context
    ):
        events2.append(e)

    msgs2 = _get_thread_messages(conversation_id, sub.identifier)
    assert len(msgs2) >= len(msgs1) + 2
    assistant_msgs = [m for m in msgs2 if m.get("role") == MessageRole.ASSISTANT]
    assert any("spooky" in m.get("content", "").lower() for m in assistant_msgs)
