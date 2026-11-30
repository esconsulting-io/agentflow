from unittest.mock import AsyncMock, patch

import pytest

from framework.agents._models import ChatTurnPayload
from framework.agents.agent import Agent
from framework.models.executable import Event, EventType
from framework.services import ServiceRegistry
from tests.fixtures.nonpersistent_agent import no_prompt_block_sources, nonpersistent_agent_admission  # noqa: F401
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

pytestmark = [pytest.mark.usefixtures("no_prompt_block_sources")]


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(
        monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4", "openai/gpt-5.4-mini"}), tenant_id="tenant-a"
    )


class _MarkerOnlyAgent(Agent):
    def __init__(self):
        super().__init__(
            name="MarkerOnlyAgent",
            max_turns=4,
        )
        self._turn = 0

    async def chat(self, messages, context, **_kwargs):  # noqa: ARG002
        self._turn += 1
        if self._turn == 1:
            yield (
                None,
                ChatTurnPayload(
                    final_response="I can pull any section you want.",
                    tool_calls=[
                        {
                            "id": "tool_1",
                            "type": "function",
                            "function": {
                                "name": "search_knowledge_base",
                                "arguments": "{}",
                            },
                        }
                    ],
                    reasoning_summary=None,
                    thinking_blocks=None,
                    reasoning_items=None,
                ),
            )
        else:
            yield (
                None,
                ChatTurnPayload(
                    final_response="Here is what is in the guide at a high level.",
                    tool_calls=[],
                    reasoning_summary=None,
                    thinking_blocks=None,
                    reasoning_items=None,
                ),
            )


@pytest.fixture(autouse=True)
def _reset_services():
    ServiceRegistry.clear()

    class _DummyLLMService:
        pass

    ServiceRegistry.register("llm_service", _DummyLLMService())
    yield
    ServiceRegistry.clear()


async def _fake_tool_execute(_self, tool_calls, context, **_kwargs):
    tool_call = tool_calls[0]
    tool_call_id = tool_call["id"]
    tool_name = tool_call["function"]["name"]

    yield Event.start(
        call_id=tool_call_id,
        name=tool_name,
        role="tool",
        input={},
        parent_call_id=context.call_id,
        root_call_id=context.root_call_id,
        seq=context.next_seq(),
    )
    yield Event.end(
        call_id=tool_call_id,
        result={"ok": True},
        parent_call_id=context.call_id,
        root_call_id=context.root_call_id,
        seq=context.next_seq(),
    )


@pytest.mark.asyncio
async def test_stream_preserves_text_and_tool_order_but_returns_only_the_final_reply():
    agent = _MarkerOnlyAgent()
    events = []

    with patch("framework.agents.agent.ToolExecutor.execute", new=_fake_tool_execute):
        async for event in agent.run(
            input="open the guide",
            stream=True,
            verbose=True,
            call_id="root_call",
            conversation_history=[],
        ):
            events.append(event)

    root_text_deltas = [
        e for e in events if e.type == EventType.DELTA and e.call_id == "root_call" and isinstance(e.content, str)
    ]
    assert [e.content for e in root_text_deltas] == [
        "I can pull any section you want.",
        "Here is what is in the guide at a high level.",
    ]

    first_text_idx = next(
        i
        for i, e in enumerate(events)
        if e.type == EventType.DELTA and e.call_id == "root_call" and e.content == "I can pull any section you want."
    )
    tool_start_idx = next(i for i, e in enumerate(events) if e.type == EventType.START and e.call_id == "tool_1")
    assert first_text_idx < tool_start_idx

    root_end = next(e for e in reversed(events) if e.type == EventType.END and e.call_id == "root_call")
    assert isinstance(root_end.content, dict)
    assert root_end.content["result"] == "Here is what is in the guide at a high level."


@pytest.mark.asyncio
async def test_marker_only_path_persists_both_text_segments_for_timeline_rehydration():
    agent = _MarkerOnlyAgent()
    persisted_segments = []

    async def outbox_segment(_handler, payload, **_kwargs):
        existing = next((row for row in persisted_segments if row.get("part_id") == payload.get("part_id")), None)
        if existing is None:
            persisted_segments.append(payload)
        else:
            existing.update(payload)
        return "outbox-row"

    async def checkpoint(**payload):
        existing = next(row for row in persisted_segments if row.get("part_id") == payload["part_id"])
        existing.update(payload)
        return True

    async def final_segment(**payload):
        persisted_segments.append(payload)
        return "final-part"

    with (
        nonpersistent_agent_admission(),
        patch("framework.agents.agent.ToolExecutor.execute", new=_fake_tool_execute),
        patch("framework.agents.agent.enqueue_outbox_and_apply", new=AsyncMock(side_effect=outbox_segment)),
        patch("framework.agents.agent.enqueue_outbox", new=AsyncMock(side_effect=outbox_segment)),
        patch(
            "framework.agents.agent.ExecutionService.checkpoint_assistant_message_state",
            new=AsyncMock(side_effect=checkpoint),
        ),
        patch(
            "framework.agents.agent.ExecutionService.record_agent_text_segment",
            new=AsyncMock(side_effect=final_segment),
        ),
        patch("framework.agents.agent.ExecutionService.log_execution_metrics", new=AsyncMock()),
        patch(
            "framework.agents.agent.ConversationService.get_pending_conversation_inputs", new=AsyncMock(return_value=[])
        ),
    ):
        events = [
            event
            async for event in agent.run(
                input="open the guide",
                stream=True,
                verbose=True,
                call_id="root_call",
                conversation_id="conv_marker_test",
                message_id="msg_marker_test",
                conversation_history=[],
                history_preloaded=True,
            )
        ]

    assert [payload["content"] for payload in persisted_segments] == [
        "I can pull any section you want.",
        "Here is what is in the guide at a high level.",
    ]
    assert all(payload["parent_call_id"] is None for payload in persisted_segments)
    assert persisted_segments[0]["seq"] < persisted_segments[1]["seq"]
    assert persisted_segments[1]["extra_metadata"]["final_response"] is True
    assert (
        next(event for event in reversed(events) if event.type == EventType.END).content["result"]
        == persisted_segments[1]["content"]
    )
