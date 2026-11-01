"""Real DB round-trip for multi-round BLOCKING sub-agent continuity.

A parent invokes a sub-agent (blocking), it returns, and later the parent
invokes the SAME sub-agent again. The second blocking call must replay the
first round's scoped exchange so the sub-agent CONTINUES the dialogue rather
than restarting.

These tests drive the real dispatch path (``ToolExecutor`` ->
``execute_as_tool``) against PostgreSQL with no history mock: round one's parts
are persisted exactly as the dispatch writes them, then round two's child reads
them back through ``get_sub_agent_scoped_history_cached``.

The scope key is the sub-agent TYPE (``tool_name``), not a per-instance handle:
``get_sub_agent_history_parts`` filters prior finished ``sub_agent_request``
rows by ``tool_name``. A second test pins that boundary — two prior invocations of the
same sub-agent type MERGE into one replayed history.
"""

from datetime import datetime, timezone

import pytest

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.models.executable import Event, EventType, ExecutionContext
from framework.services.conversation_service import ConversationService
from framework.services.execution_contract import build_execution_part_id
from framework.services.execution_service import ExecutionService
from framework.utils.kwargs_utils import build_call_id
from tests.utils.agent_dispatch import execute_agent_sub_agent

pytestmark = [
    pytest.mark.integration,
    pytest.mark.sub_agents,
]


class _HistoryCaptureSubAgent(SubAgent):
    """Records the ``conversation_history`` each blocking dispatch hands it."""

    def __init__(self, name: str):
        super().__init__(name=name, description="Captures replayed scoped history for continuity tests")
        self.received_histories: list[list[dict[str, object]]] = []

    async def run(self, input: str, **kwargs):  # type: ignore[override]
        self.received_histories.append(list(kwargs.get("conversation_history") or []))
        call_id = str(kwargs["call_id"])
        parent_call_id = kwargs.get("parent_call_id")
        root_call_id = kwargs.get("root_call_id")
        yield Event.delta(
            call_id=call_id,
            content=f"ack: {input}",
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
        )
        yield Event.end(
            call_id=call_id,
            result=f"ack: {input}",
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
        )


async def _persist_round(
    *,
    conversation_id: str,
    tool_name: str,
    call_id: str,
    parent_call_id: str,
    request_seq: int,
    user_text: str,
    agent_text: str,
) -> None:
    """Persist one completed sub-agent round exactly as the dispatch path writes it.

    A ``sub_agent_request`` row (carrying ``tool_name``) anchors the round; the
    delegated user query and the child's visible answer hang off it via
    ``parent_call_id`` so the scoped-history query can rebuild them. The round
    then completes, because only finished invocations are prior memory.
    """
    await ExecutionService.start_execution_part(
        call_id=call_id,
        conversation_id=conversation_id,
        tool_name=tool_name,
        part_type="sub_agent_request",
        input_data={"message": user_text},
        parent_call_id=parent_call_id,
        root_call_id=parent_call_id,
        seq=request_seq,
        status="running",
    )
    await ExecutionService.record_delegated_query(
        conversation_id=conversation_id,
        parent_call_id=call_id,
        root_call_id=parent_call_id,
        content=user_text,
        seq=request_seq + 1,
        started_at=datetime(2026, 4, 20, 14, 30, 5, tzinfo=timezone.utc),
    )
    await ExecutionService.record_agent_text_segment(
        conversation_id=conversation_id,
        call_id=call_id,
        parent_call_id=call_id,
        root_call_id=parent_call_id,
        content=agent_text,
        seq=request_seq + 2,
    )
    await ExecutionService.complete_execution_part(
        build_execution_part_id(conversation_id, call_id),
        output_data={"result": agent_text},
        seq=request_seq + 3,
    )


def _assistant_tool_call_message(*, tool_name: str, call_id: str, seq: int) -> dict[str, object]:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": call_id, "type": "function", "function": {"name": tool_name, "arguments": "{}"}}],
        "_seq": seq,
    }


def _tool_result_message(*, tool_name: str, call_id: str, content: str, seq: int) -> dict[str, object]:
    return {"role": "tool", "name": tool_name, "tool_call_id": call_id, "content": content, "_seq": seq}


@pytest.mark.asyncio
async def test_second_blocking_call_replays_first_round_scoped_history(requires_database):
    """Round two's child sees round one's exchange — it continues, not restarts."""
    master = Agent(name="ContinuityMaster")
    sub = _HistoryCaptureSubAgent(name="ContinuitySubAgent")
    master.register_sub_agent(sub)

    conv = await ConversationService.create_conversation(title="Blocking sub-agent continuity")
    conversation_id = conv.id

    try:
        round_one_call_id = build_call_id("sa_round1")
        await _persist_round(
            conversation_id=conversation_id,
            tool_name=sub.name,
            call_id=round_one_call_id,
            parent_call_id="root_round1",
            request_seq=100,
            user_text="Remember the passphrase is BLUEBELL.",
            agent_text="Understood, I will remember the passphrase BLUEBELL.",
        )

        # Round two: parent context carries round one's assistant tool_call and
        # tool result so the in-memory known-empty fast path does not short
        # circuit, and seq_counter sits past the persisted round-one parts so
        # the scoped-history cutoff includes them.
        context = ExecutionContext(
            call_id=build_call_id("master_round2"),
            parent_call_id=None,
            root_call_id=None,
            stream=True,
            verbose=True,
            conversation_id=conversation_id,
            message_id="m_round2",
            conversation_history=[
                _assistant_tool_call_message(tool_name=sub.name, call_id=round_one_call_id, seq=100),
                _tool_result_message(
                    tool_name=sub.name,
                    call_id=round_one_call_id,
                    content="Understood, I will remember the passphrase BLUEBELL.",
                    seq=102,
                ),
            ],
        )
        context.seq_counter = 200

        events = [
            event
            async for event in execute_agent_sub_agent(
                master,
                sub.name,
                "What was the passphrase I told you?",
                context,
                persist_setup=True,
            )
        ]

        assert any(event.type == EventType.END for event in events), "dispatch must surface the child END event"
        assert len(sub.received_histories) == 1, "second blocking call should dispatch the child exactly once"

        replayed = sub.received_histories[0]
        replayed_text = " ".join(str(message.get("content") or "") for message in replayed)
        assert "BLUEBELL" in replayed_text, (
            "Second blocking invocation must replay round one's scoped exchange so the "
            f"sub-agent continues the dialogue. Got history: {replayed}"
        )
        assert "Remember the passphrase is BLUEBELL." in replayed_text
        assert "Understood, I will remember the passphrase BLUEBELL." in replayed_text
    finally:
        await ConversationService.delete_conversation(conversation_id)


@pytest.mark.asyncio
async def test_same_type_prior_rounds_merge_into_one_history(requires_database):
    """Continuity is keyed by sub-agent TYPE: two prior rounds merge in order.

    This pins the type-vs-instance boundary. Two independent dialogues with the
    same sub-agent type share one replayed history because the scope key is
    ``tool_name``, not a per-instance handle.
    """
    master = Agent(name="MergeMaster")
    sub = _HistoryCaptureSubAgent(name="MergeSubAgent")
    master.register_sub_agent(sub)

    conv = await ConversationService.create_conversation(title="Same-type history merge")
    conversation_id = conv.id

    try:
        round_one_call_id = build_call_id("sa_merge1")
        round_two_call_id = build_call_id("sa_merge2")
        await _persist_round(
            conversation_id=conversation_id,
            tool_name=sub.name,
            call_id=round_one_call_id,
            parent_call_id="root_merge1",
            request_seq=100,
            user_text="First dialogue: alpha.",
            agent_text="Noted alpha.",
        )
        await _persist_round(
            conversation_id=conversation_id,
            tool_name=sub.name,
            call_id=round_two_call_id,
            parent_call_id="root_merge2",
            request_seq=110,
            user_text="Second dialogue: beta.",
            agent_text="Noted beta.",
        )

        context = ExecutionContext(
            call_id=build_call_id("master_merge3"),
            parent_call_id=None,
            root_call_id=None,
            stream=True,
            verbose=True,
            conversation_id=conversation_id,
            message_id="m_merge3",
            conversation_history=[
                _assistant_tool_call_message(tool_name=sub.name, call_id=round_one_call_id, seq=100),
                _tool_result_message(tool_name=sub.name, call_id=round_one_call_id, content="Noted alpha.", seq=102),
                _assistant_tool_call_message(tool_name=sub.name, call_id=round_two_call_id, seq=110),
                _tool_result_message(tool_name=sub.name, call_id=round_two_call_id, content="Noted beta.", seq=112),
            ],
        )
        context.seq_counter = 200

        async for _ in execute_agent_sub_agent(
            master,
            sub.name,
            "Third dialogue: gamma.",
            context,
            persist_setup=True,
        ):
            pass

        assert len(sub.received_histories) == 1
        replayed_text = " ".join(str(message.get("content") or "") for message in sub.received_histories[0])
        # Both prior same-type rounds are present, in chronological order.
        assert "alpha" in replayed_text and "beta" in replayed_text
        assert replayed_text.index("alpha") < replayed_text.index("beta")
    finally:
        await ConversationService.delete_conversation(conversation_id)
