"""Tests for per-user-message datetime context across LLM history.

Every user turn is stamped at assembly time with a compact ``<sent_at/>``
anchor derived from its part's immutable ``conversation_parts.started_at``, by
one shared helper that all history producers route through. The newest anchor
is the current time, so the trailing runtime-context system message no longer
carries a per-request datetime block at all -- there is no fallback branch.
Runs with no part-backed trigger stamp their newest message from the run's own
start instant instead.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from agentflow_core import conversation_part_store
from agentflow_core.agents._prompt_mixin import PromptMixin
from agentflow_core.app.endpoints import chat_message_persistence
from agentflow_core.artifacts.context_writer import build_artifact_summary_event_payload
from agentflow_core.context.message_roles import USER_TURN_STARTED_AT_KEY, MessageRole
from agentflow_core.context.turn_input import TURN_INPUT_ENRICHMENT_KEY
from agentflow_core.conversations.conversation_records import message_records
from agentflow_core.conversations.history_rebuilder import resolve_user_turn_started_at, stamp_user_message
from agentflow_core.database.base import SYSTEM_EVENT_PART_TYPE, ConversationPartData
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.model_requests.message_seq import SEQ_KEY
from agentflow_core.prompts.runtime_blocks import RuntimePromptBlockGroups


class _MixinHost(PromptMixin):
    """Minimal stub surfacing PromptMixin methods without pulling in Agent."""

    def __init__(self):
        pass


# ---------------------------------------------------------------------------
# History rebuilder integration — wrap applied to user parts
# ---------------------------------------------------------------------------


def _make_rebuilder_instance(parts: list[ConversationPartData]):
    """Import here to avoid triggering DB imports at module load."""
    from agentflow_core.conversations.history_rebuilder import _HistoryRebuilder

    return _HistoryRebuilder(conversation_id=parts[0].conversation_id, parent_call_id=None, all_parts=parts)


def test_artifact_summary_between_questions_does_not_add_a_user_send_time():
    user_part_a = ConversationPartData(
        id="p1",
        conversation_id="conv",
        part_type="user",
        seq=0,
        content="first question",
        started_at=datetime(2026, 4, 20, 9, 0, 0),
    )
    user_part_b = ConversationPartData(
        id="p2",
        conversation_id="conv",
        part_type="user",
        seq=2,
        content="follow_up",
        started_at=datetime(2026, 4, 21, 10, 0, 0),
    )
    payload = build_artifact_summary_event_payload(
        artifact_id="art_123", artifact_type="chart", label="Signups", status="Ready", summary="Weekly signups"
    )
    event = ConversationPartData(
        id=payload["part_id"],
        conversation_id="conv",
        part_type=SYSTEM_EVENT_PART_TYPE,
        seq=1,
        content=payload["content"],
        extra_metadata=payload["extra_metadata"],
        started_at=datetime(2026, 4, 20, 9, 0, 7),
    )
    history = _make_rebuilder_instance([user_part_a, event, user_part_b]).run()
    msg_a, summary, msg_b = history
    assert [m["content"].count("<sent_at ") for m in history] == [1, 0, 1]
    assert '<event_at utc="2026-04-20T09:00:07+00:00"/>' in summary["content"]
    assert "Weekly signups" in summary["content"]
    assert [record.label for message in history for record in message_records(message)] == [
        "User | 2026-04-20T09:00Z",
        "Event | 2026-04-20T09:00Z",
        "User | 2026-04-21T10:00Z",
    ]
    assert 'utc="2026-04-20T09:00:00+00:00"' in msg_a["content"]
    assert "first question" in msg_a["content"]
    assert 'utc="2026-04-21T10:00:00+00:00"' in msg_b["content"]
    assert "follow_up" in msg_b["content"]


def test_stamping_preserves_multipart_vision_content_with_sent_at_anchor():
    content = [
        {"type": "text", "text": "describe this image"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
    ]
    message = {"role": MessageRole.USER, "content": content}
    stamp_user_message(message, datetime(2026, 4, 20, 14, 30, 0))

    assert message["content"][0] == {
        "type": "text",
        "text": '<turn_context>\n<sent_at utc="2026-04-20T14:30:00+00:00"/>\n</turn_context>',
    }
    assert message["content"][1:] == content


def test_live_turn_prefix_matches_rebuilt_replay_through_tool_result():
    """Turn N live rendering must match turn N+1 replay through the last tool result.

    With the volatile datetime gone from the trailing runtime-context message,
    a turn whose only request-scoped block was that datetime now emits no
    trailing message at all. Session context such as user memory is built into
    the stable system prefix outside this active-turn injector.
    """
    host = _MixinHost()
    started_at = datetime(2026, 4, 20, 14, 30, 0)
    tool_call_id = str(uuid4())
    root_call_id = str(uuid4())
    conversation_id = str(uuid4())
    live_messages = [
        {"role": "system", "content": "stable system prefix"},
        {
            "role": MessageRole.USER,
            "content": "look this up",
            USER_TURN_STARTED_AT_KEY: started_at,
        },
        {
            "role": MessageRole.ASSISTANT,
            "tool_calls": [
                {
                    "id": tool_call_id,
                    "type": "function",
                    "function": {"name": "lookup", "arguments": json.dumps({"query": "x"})},
                }
            ],
        },
        {
            "role": MessageRole.TOOL,
            "tool_call_id": tool_call_id,
            "name": "lookup",
            "content": json.dumps({"answer": "ok"}),
        },
    ]
    request_context = RuntimeContext(
        memory_enabled=True,
        runtime_prompt_blocks={
            "page": "<page_context>Pipeline</page_context>",
            "user_memory": "<user_memory>\n- prefers terse answers\n</user_memory>",
        },
    )

    live_rendered = host._inject_runtime_context_into_messages(
        messages=live_messages,
        request_context=request_context,
    )

    parts = [
        ConversationPartData(
            id=str(uuid4()),
            conversation_id=conversation_id,
            part_type="user",
            seq=1,
            content="look this up",
            enrichment_data={
                TURN_INPUT_ENRICHMENT_KEY: chat_message_persistence._build_persisted_turn_input(
                    "look this up", request_context=request_context, runtime_prompt_groups=RuntimePromptBlockGroups()
                )
            },
            started_at=started_at,
        ),
        ConversationPartData(
            id=str(uuid4()),
            conversation_id=conversation_id,
            part_type="tool_request",
            seq=2,
            call_id=tool_call_id,
            parent_call_id=root_call_id,
            root_call_id=root_call_id,
            tool_name="lookup",
            input_data={"query": "x"},
            status="running",
        ),
        ConversationPartData(
            id=str(uuid4()),
            conversation_id=conversation_id,
            part_type="tool_response",
            seq=3,
            call_id=tool_call_id,
            parent_call_id=root_call_id,
            root_call_id=root_call_id,
            tool_name="lookup",
            output_data={"answer": "ok"},
            status="completed",
        ),
    ]
    replayed = _make_rebuilder_instance(parts).run()

    stable_message_keys_to_strip = {USER_TURN_STARTED_AT_KEY, SEQ_KEY}
    live_stable_prefix = [
        {key: value for key, value in message.items() if key != USER_TURN_STARTED_AT_KEY}
        for message in live_rendered[1:4]
    ]
    replayed_stable_prefix = [
        {key: value for key, value in message.items() if key not in stable_message_keys_to_strip}
        for message in replayed
    ]
    assert live_stable_prefix == replayed_stable_prefix
    assert replayed[0]["content"].endswith("</turn_context>\n\nlook this up")
    assert replayed[0]["content"].count("<page_context>Pipeline</page_context>") == 1
    # The stamped user turn carries the time, so the trailing runtime-context
    # message has nothing left to say and is not emitted at all.
    assert len(live_rendered) == 4
    assert all("<datetime " not in str(message.get("content")) for message in live_rendered)
    assert all("<user_memory>" not in str(message.get("content")) for message in live_rendered)
    assert "<user_memory>" not in replayed[0]["content"]


# ---------------------------------------------------------------------------
# One stamp, every producer — the anti-drift contract
# ---------------------------------------------------------------------------


def _stamped_user_messages_for_one_part(started_at, content="look this up"):
    """Render the same user part through all three history producers."""
    from agentflow_core.conversations.history_rebuilder import build_sub_agent_scoped_history

    part = ConversationPartData(
        id=str(uuid4()),
        conversation_id=str(uuid4()),
        part_type="user",
        seq=1,
        content=content,
        started_at=started_at,
    )
    root = _make_rebuilder_instance([part]).run()[0]
    scoped = build_sub_agent_scoped_history([part])[0]
    live = _MixinHost()._inject_runtime_context_into_messages(
        messages=[{"role": MessageRole.USER, "content": content, USER_TURN_STARTED_AT_KEY: started_at}],
        request_context=RuntimeContext(memory_enabled=True),
    )[0]
    return root, scoped, live


def test_one_part_renders_identical_stamped_bytes_on_every_history_producer():
    """The live append, the root rebuild and the scoped rebuild must agree byte-for-byte.

    This is the whole point of the change: turn N writes a prompt-cache prefix
    that turn N+1's rebuild has to read back. If any producer rendered the same
    part differently, every conversation would take a cache break on the turn
    after it was sent -- exactly the defeater this change removes.
    """
    root, scoped, live = _stamped_user_messages_for_one_part(datetime(2026, 4, 20, 14, 30, 5))

    rendered = {root["content"], scoped["content"], live["content"]}
    assert len(rendered) == 1
    assert rendered.pop() == (
        '<turn_context>\n<sent_at utc="2026-04-20T14:30:05+00:00"/>\n</turn_context>\n\nlook this up'
    )
    # And the anchor is the outermost prefix on all three, never buried.
    assert all(str(message["content"]).startswith("<turn_context>\n<sent_at ") for message in (root, scoped, live))


def test_stamp_comes_from_the_persisted_send_time_not_the_assembly_clock():
    """A part sent years ago must still render its own send time on every rebuild.

    Reading a wall clock at assembly would make the bytes change on every
    request, which is the failure mode this whole mechanism exists to avoid.
    """
    long_ago = datetime(2019, 3, 4, 5, 6, 7)
    root, scoped, live = _stamped_user_messages_for_one_part(long_ago)

    for message in (root, scoped, live):
        assert '<sent_at utc="2019-03-04T05:06:07+00:00"/>' in message["content"]
        assert str(datetime.now(timezone.utc).year) not in str(message["content"])

    # And re-rendering the same part later is still the same bytes.
    again_root, again_scoped, again_live = _stamped_user_messages_for_one_part(long_ago)
    assert (again_root["content"], again_scoped["content"], again_live["content"]) == (
        root["content"],
        scoped["content"],
        live["content"],
    )


# ---------------------------------------------------------------------------
# Choosing the send time for the run's newest message
# ---------------------------------------------------------------------------


def test_persisted_part_timestamp_outranks_the_run_clock():
    persisted = datetime(2026, 4, 20, 14, 30, 5, tzinfo=timezone.utc)
    run_started_at = datetime(2030, 1, 1, tzinfo=timezone.utc)

    assert resolve_user_turn_started_at(persisted, run_started_at) == persisted


def test_run_without_a_persisted_part_falls_back_to_the_run_start_instant():
    """Scheduled / automation runs have no user ``conversation_parts`` row.

    Their trigger message is never persisted and therefore never rebuilt, so
    reading the clock once at run start cannot desynchronize a later replay --
    and it keeps the whole intra-run tool loop byte-stable.
    """
    run_started_at = datetime(2026, 4, 20, 14, 30, 5, tzinfo=timezone.utc)

    assert resolve_user_turn_started_at(None, run_started_at) == run_started_at


@pytest.mark.asyncio
async def test_eval_environment_run_stamps_the_same_bytes_live_and_on_rebuild(monkeypatch):
    """A environment run's whole point is that the agent's clock does not move.

    The frozen moment is applied where the user row is WRITTEN, so the live
    turn's anchor and every later rebuild of that same turn read one stored
    value. There is no second code path that could resolve the frozen moment
    differently at read time -- which is exactly how the previous
    read-time-only version broke: it gave the live turn the frozen moment and
    the rebuilt turn the wall clock the row actually carried.
    """
    from agentflow_core.app.endpoints import chat_preparation as prep_mod
    from agentflow_core.evals.reference import CORE_EVAL_REFERENCE_DATETIME

    persisted: dict[str, Any] = {}

    async def _fake_persist(**kwargs):
        persisted.update(kwargs)
        return SimpleNamespace(started_at=kwargs["started_at"], seq=kwargs["seq"])

    monkeypatch.setattr(prep_mod.ConversationService, "add_user_message_part", _fake_persist)
    monkeypatch.setattr(
        conversation_part_store,
        "reserve_conversation_part_seq_block",
        AsyncMock(return_value=7),
    )

    _seq, started_at = await chat_message_persistence.reserve_seq_and_persist_user_message(
        conversation_id="conv_1",
        message_id="msg_1",
        content="what is the status?",
        log_label="test",
        eval_environment="generic",
    )

    # The row carries the environment moment, so the live stamp and the rebuild
    # stamp are the same call on the same value.
    assert persisted["started_at"] == CORE_EVAL_REFERENCE_DATETIME.astimezone(timezone.utc)
    live = {"role": "user", "content": "what is the status?"}
    stamp_user_message(live, resolve_user_turn_started_at(started_at, datetime(2030, 1, 1, tzinfo=timezone.utc)))
    rebuilt = {"role": "user", "content": "what is the status?"}
    stamp_user_message(rebuilt, persisted["started_at"])
    assert live["content"] == rebuilt["content"]
    assert str(CORE_EVAL_REFERENCE_DATETIME.year) in str(live["content"])
