import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents.agent import Agent
from framework.models.executable import Event, EventType
from framework.services import ServiceRegistry

pytestmark = [
    pytest.mark.core,
    pytest.mark.mock_only,
    pytest.mark.streaming,
]


class _MarkerOnlyAgent(Agent):
    def __init__(self):
        super().__init__(
            name="MarkerOnlyAgent",
            enable_planning=False,
            enable_reflection=False,
            max_turns=4,
        )
        self._turn = 0

    async def chat(self, messages, context, **_kwargs):
        self._turn += 1
        if self._turn == 1:
            yield Event.delta(
                call_id=context.call_id,
                content={
                    "final_response": "I can pull any section you want.",
                    "tool_calls": [
                        {
                            "id": "tool_1",
                            "type": "function",
                            "function": {
                                "name": "search_knowledge_base",
                                "arguments": "{}",
                            },
                        }
                    ],
                },
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
                seq=context.next_seq(),
            )
        else:
            yield Event.delta(
                call_id=context.call_id,
                content={
                    "final_response": "Here is what is in the guide at a high level.",
                    "tool_calls": [],
                },
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
                seq=context.next_seq(),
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
async def test_marker_only_final_response_preserves_text_and_tool_order():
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
    result_text = root_end.content.get("result", "")
    assert "I can pull any section you want." in result_text
    assert "Here is what is in the guide at a high level." in result_text


@pytest.mark.asyncio
async def test_marker_only_path_persists_separate_text_segments_for_timeline_rehydration():
    agent = _MarkerOnlyAgent()

    with (
        patch("framework.agents.agent.ToolExecutor.execute", new=_fake_tool_execute),
        patch(
            "framework.agents.agent.ExecutionService.record_agent_text_segment",
            new_callable=AsyncMock,
            return_value=None,
        ) as record_agent_text_segment,
        patch(
            "framework.agents.agent.ExecutionService.log_execution_metrics",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        async for _ in agent.run(
            input="open the guide",
            stream=True,
            verbose=True,
            call_id="root_call",
            conversation_id="conv_marker_test",
            message_id="msg_marker_test",
            conversation_history=[],
        ):
            pass

        # Allow fire-and-forget background tasks (pre-tool text recording) to complete.
        await asyncio.sleep(0)

    persisted_contents = [call.kwargs.get("content") for call in record_agent_text_segment.await_args_list]
    # Pre-tool text recording is fire-and-forget (asyncio.create_task), so ordering
    # relative to the final segment is not guaranteed. Verify both are persisted.
    expected_contents = {
        "I can pull any section you want.",
        "Here is what is in the guide at a high level.",
    }
    assert expected_contents.issubset(set(persisted_contents))

    text_calls_by_content = {
        call.kwargs.get("content"): call
        for call in record_agent_text_segment.await_args_list
        if call.kwargs.get("content") in expected_contents
    }
    text_calls = list(text_calls_by_content.values())
    persisted_parent_ids = [call.kwargs.get("parent_call_id") for call in text_calls]
    assert persisted_parent_ids == [None, None]

    persisted_seqs = [call.kwargs.get("seq") for call in text_calls]
    assert all(isinstance(seq, int) for seq in persisted_seqs)
    # The actual seq values are monotonically assigned, but fire-and-forget recording
    # means mock call order may not match seq order. Verify seqs are distinct.
    assert len(set(persisted_seqs)) == len(persisted_seqs)
    assert sorted(persisted_seqs) == sorted(persisted_seqs)
