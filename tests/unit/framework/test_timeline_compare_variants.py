"""Timeline read-path coverage for compare-variant turns.

A compare turn fans one user message into several root executions that share a
base handle (``call_root``, ``call_root__v1``, ...). The builder has to hand the
UI one assistant card per variant on reload, without letting turn-level parts
that carry no root execution (model-change or cancellation pills) collapse the
split back into a single card.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from framework.database.base import ConversationPartData, ConversationRunData
from framework.services.timeline_service import TimelineBuilder

pytestmark = [pytest.mark.unit]

_CONVERSATION_START = datetime(2026, 6, 22, 12, 0, tzinfo=timezone.utc)


def _part(
    *,
    part_id: str,
    part_type: str,
    seq: int,
    content: str,
    root_call_id: str | None = None,
    extra_metadata: dict[str, Any] | None = None,
) -> ConversationPartData:
    return ConversationPartData(
        id=part_id,
        conversation_id="conv_compare",
        part_type=part_type,
        seq=seq,
        content=content,
        call_id=root_call_id,
        root_call_id=root_call_id,
        status="completed" if part_type == "agent_text" else None,
        started_at=_CONVERSATION_START + timedelta(seconds=seq),
        completed_at=_CONVERSATION_START + timedelta(seconds=seq),
        extra_metadata=extra_metadata or {},
    )


def _model_change_event(*, seq: int) -> ConversationPartData:
    """A model-change pill: persisted with no root execution of its own."""
    return _part(
        part_id="model_change_1",
        part_type="system_event",
        seq=seq,
        content="<system_events>Model changed</system_events>",
        extra_metadata={"trigger_type": "chat_configuration", "trigger_display": "Model changed"},
    )


def _compare_turn_parts(*, extra_parts: list[ConversationPartData] | None = None) -> list[ConversationPartData]:
    return [
        _part(part_id="user_1", part_type="user", seq=1, content="Compare these"),
        _part(part_id="agent_v0", part_type="agent_text", seq=3, content="Answer A", root_call_id="call_root"),
        _part(part_id="agent_v1", part_type="agent_text", seq=4, content="Answer B", root_call_id="call_root__v1"),
        *(extra_parts or []),
    ]


def _assistant_messages(parts: list[ConversationPartData]) -> list[dict[str, Any]]:
    return [m for m in TimelineBuilder(parts, metrics=[]).build() if m["role"] == "assistant"]


def _variant_cards(parts: list[ConversationPartData]) -> list[tuple[str, str, int]]:
    return [
        (
            m["content"],
            m["metadata"]["compare_group_id"],
            m["metadata"]["variant_index"],
        )
        for m in _assistant_messages(parts)
    ]


def test_compare_turn_renders_one_assistant_card_per_variant():
    assert _variant_cards(_compare_turn_parts()) == [
        ("Answer A", "call_root", 0),
        ("Answer B", "call_root", 1),
    ]


def _run(*, message_id: str, root_call_id: str, agent_id: str) -> ConversationRunData:
    return ConversationRunData(
        id=root_call_id,
        conversation_id="conv_compare",
        message_id=message_id,
        root_call_id=root_call_id,
        status="completed",
        started_at=_CONVERSATION_START,
        updated_at=_CONVERSATION_START,
        metadata={"agent_id": agent_id},
    )


def test_reloaded_responses_keep_their_executing_agent_across_turns_and_variants():
    """A later agent switch must not relabel earlier replies or comparison cards."""
    parts = _compare_turn_parts() + [
        _part(part_id="user_2", part_type="user", seq=5, content="Another question"),
        _part(part_id="agent_2", part_type="agent_text", seq=6, content="Answer C", root_call_id="call_research"),
    ]
    runs = [
        _run(message_id="user_2", root_call_id="call_research", agent_id="research-agent"),
        _run(message_id="user_1", root_call_id="call_root", agent_id="tasks-agent"),
    ]
    messages = TimelineBuilder(parts, metrics=[], runs=runs).build()

    assert [(m["content"], m["metadata"].get("agent_id")) for m in messages if m["role"] == "assistant"] == [
        ("Answer A", "tasks-agent"),
        ("Answer B", "tasks-agent"),
        ("Answer C", "research-agent"),
    ]


def test_agent_identity_matches_the_response_root_instead_of_the_latest_run_for_the_user_message():
    """Retries share a user message, but each retained root has its own identity."""
    runs = [
        _run(message_id="user_1", root_call_id="call_retry", agent_id="research-agent"),
        _run(message_id="user_1", root_call_id="call_root", agent_id="tasks-agent"),
    ]
    messages = TimelineBuilder(_compare_turn_parts(), metrics=[], runs=runs).build()

    assert [m["metadata"].get("agent_id") for m in messages if m["role"] == "assistant"] == [
        "tasks-agent",
        "tasks-agent",
    ]


def test_leading_model_change_event_does_not_collapse_the_compare_split():
    parts = _compare_turn_parts()
    parts.insert(1, _model_change_event(seq=2))

    assert _variant_cards(parts) == [
        ("Answer A", "call_root", 0),
        ("Answer B", "call_root", 1),
    ]


def test_trailing_system_event_does_not_collapse_the_compare_split():
    parts = _compare_turn_parts(extra_parts=[_model_change_event(seq=5)])

    assert _variant_cards(parts) == [
        ("Answer A", "call_root", 0),
        ("Answer B", "call_root", 1),
    ]


def test_system_event_rides_with_the_turn_and_is_rendered_once():
    parts = _compare_turn_parts()
    parts.insert(1, _model_change_event(seq=2))

    messages = TimelineBuilder(parts, metrics=[]).build()

    assert [(m["role"], m["id"]) for m in messages] == [
        ("user", "user_1"),
        ("event", "model_change_1"),
        ("assistant", "agent_v0"),
        ("assistant", "agent_v1"),
    ]


def test_single_completion_turn_is_untouched_by_the_compare_split():
    parts = [
        _part(part_id="user_1", part_type="user", seq=1, content="Just answer"),
        _model_change_event(seq=2),
        _part(part_id="agent_1", part_type="agent_text", seq=3, content="Answer", root_call_id="call_root"),
    ]

    messages = TimelineBuilder(parts, metrics=[]).build()
    assistant_messages = [m for m in messages if m["role"] == "assistant"]

    assert [(m["role"], m["id"]) for m in messages] == [
        ("user", "user_1"),
        ("event", "model_change_1"),
        ("assistant", "agent_1"),
    ]
    assert assistant_messages[0]["content"] == "Answer"
    assert assistant_messages[0]["metadata"]["root_call_id"] == "call_root"
    assert "compare_group_id" not in assistant_messages[0]["metadata"]
    assert "variant_index" not in assistant_messages[0]["metadata"]


class _ScanCountingParts(list):
    """Parts list that records every full iteration over itself."""

    def __init__(self, items: list[ConversationPartData]) -> None:
        super().__init__(items)
        self.scans = 0

    def __iter__(self):
        self.scans += 1
        return super().__iter__()


def _ordinary_conversation(turn_count: int) -> list[ConversationPartData]:
    parts: list[ConversationPartData] = []
    for turn in range(turn_count):
        parts.append(_part(part_id=f"user_{turn}", part_type="user", seq=turn * 2, content="Question"))
        parts.append(
            _part(
                part_id=f"agent_{turn}",
                part_type="agent_text",
                seq=turn * 2 + 1,
                content="Answer",
                root_call_id=f"call_root_{turn}",
            )
        )
    return parts


def _parts_scans_for_conversation(turn_count: int) -> int:
    parts = _ScanCountingParts(_ordinary_conversation(turn_count))
    TimelineBuilder(parts, metrics=[]).build()
    return parts.scans


def test_compare_group_lookup_stays_bounded_as_the_conversation_grows():
    """Compare grouping is indexed once, so build cost cannot be O(messages x parts)."""
    small = _parts_scans_for_conversation(2)
    large = _parts_scans_for_conversation(40)

    assert small == large, f"parts scans grew with conversation size: {small} -> {large}"
