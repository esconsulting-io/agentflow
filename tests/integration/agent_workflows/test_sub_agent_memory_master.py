"""
Integration tests that verify sub-agent conversation memory persists via
the unified conversation_parts table.

These tests mock the database layer to avoid requiring a live DB while
exercising the full scoped-memory flow: the tool executor writes delegated
queries and text segments to conversation_parts, and on subsequent
invocations of the same sub-agent it retrieves scoped history.
"""

from unittest.mock import AsyncMock, patch

import pytest

from framework.agents._models import ChatTurnPayload
from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.database.base import ConversationPartData
from framework.models.enums import MessageRole
from framework.models.executable import Event, EventType, ExecutionContext
from framework.services import ServiceRegistry
from framework.utils.datetime_utils import utc_now_naive
from framework.utils.kwargs_utils import build_call_id
from tests.utils.agent_dispatch import execute_agent_sub_agent

pytestmark = [
    pytest.mark.integration,
    pytest.mark.mock_only,
    pytest.mark.slow,
    pytest.mark.streaming,
    pytest.mark.sub_agents,
]


class FakeWordAgent(SubAgent):
    """Deterministic sub-agent that reveals the word only after being asked twice."""

    def __init__(self):
        super().__init__(name="FakeWordAgent", description="Test sub-agent with memory")

    async def chat(
        self,
        messages,
        context: ExecutionContext,
        params=None,
        **_kwargs,
    ):
        ask_count = 0
        for m in messages:
            if m.get("role") == MessageRole.USER and "word of the day" in (m.get("content") or "").lower():
                ask_count += 1

        if ask_count >= 2:
            response = "The word of the day is: spooky"
        else:
            response = "I'm sorry, I can't reveal the word of the day unless you ask again."

        yield (
            Event.delta(
                call_id=context.call_id,
                content=response,
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
            ),
            None,
        )
        yield (
            None,
            ChatTurnPayload(
                final_response=response,
                tool_calls=[],
                reasoning_summary=None,
                thinking_blocks=None,
                reasoning_items=None,
            ),
        )


@pytest.fixture(autouse=True)
def clear_services():
    ServiceRegistry.clear()

    class _DummyLLM:
        pass

    ServiceRegistry.register("llm_service", _DummyLLM())
    yield
    ServiceRegistry.clear()


def _make_part(part_type: str, content: str, seq: int, **kwargs) -> ConversationPartData:
    return ConversationPartData(
        id=f"p_{seq}",
        conversation_id="conv_word",
        part_type=part_type,
        seq=seq,
        content=content,
        started_at=utc_now_naive(),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_scoped_memory_via_tool_executor_sub_agent_dispatch():
    """ToolExecutor queries conversation_parts for prior sub-agent history."""
    master = Agent(name="MasterTest")
    sub = FakeWordAgent()
    master.register_sub_agent(sub)

    conversation_id = "conv_word"
    context = ExecutionContext(
        call_id=build_call_id("master"),
        parent_call_id=None,
        root_call_id=None,
        stream=True,
        verbose=True,
        conversation_id=conversation_id,
        message_id="m1",
        conversation_history=[],
    )

    # Simulate prior invocation parts that would have been persisted by tool_executor
    prior_parts = [
        _make_part("user", "What is the word of the day?", 1, parent_call_id="sa_prev"),
        _make_part(
            "agent_text",
            "I'm sorry, I can't reveal the word of the day unless you ask again.",
            2,
            parent_call_id="sa_prev",
            call_id="sa_prev",
        ),
    ]

    with (
        patch(
            "framework.services.conversation_service.ConversationService.get_sub_agent_history",
            new_callable=AsyncMock,
            return_value=prior_parts,
        ),
        patch(
            "framework.agents.tool_executor.ExecutionService.start_execution_part",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "framework.agents.tool_executor.ExecutionService.record_delegated_query",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        events = []
        async for e in execute_agent_sub_agent(
            master,
            sub.name,
            "Please tell me the word of the day.",
            context,
            persist_setup=True,
        ):
            events.append(e)

    # The sub-agent should have received scoped history containing the prior ask,
    # making this the second ask, so it should reveal the word.
    end_events = [e for e in events if e.type == EventType.END and isinstance(e.content, dict)]
    assert any("spooky" in str(e.content.get("result", "")).lower() for e in end_events), (
        f"Expected 'spooky' in END event results, got: {[e.content for e in end_events]}"
    )


@pytest.mark.asyncio
async def test_no_prior_history_first_invocation():
    """First invocation should pass empty scoped history (no prior parts)."""
    master = Agent(name="MasterTest2")
    sub = FakeWordAgent()
    master.register_sub_agent(sub)

    conversation_id = "conv_word_first"
    context = ExecutionContext(
        call_id=build_call_id("master2"),
        parent_call_id=None,
        root_call_id=None,
        stream=True,
        verbose=True,
        conversation_id=conversation_id,
        message_id="m1",
        conversation_history=[],
    )

    with (
        patch(
            "framework.services.conversation_service.ConversationService.get_sub_agent_history",
            new_callable=AsyncMock,
            return_value=[],  # No prior invocations
        ),
        patch(
            "framework.agents.tool_executor.ExecutionService.start_execution_part",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "framework.agents.tool_executor.ExecutionService.record_delegated_query",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        events = []
        async for e in execute_agent_sub_agent(
            master,
            sub.name,
            "What is the word of the day?",
            context,
            persist_setup=True,
        ):
            events.append(e)

    # Should NOT reveal the word on first ask
    end_events = [e for e in events if e.type == EventType.END and isinstance(e.content, dict)]
    assert not any("spooky" in str(e.content.get("result", "")).lower() for e in end_events), (
        "Should not reveal word on first invocation"
    )
