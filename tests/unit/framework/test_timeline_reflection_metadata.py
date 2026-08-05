from datetime import datetime, timezone

import pytest

from framework.database.base import ConversationPartData
from framework.services.timeline_service import TimelineBuilder

pytestmark = [pytest.mark.unit]


def _part(
    *,
    part_id: str,
    part_type: str,
    seq: int,
    content: str | None = None,
    extra_metadata: dict[str, object] | None = None,
) -> ConversationPartData:
    return ConversationPartData(
        id=part_id,
        conversation_id="conv_reflection_replay",
        part_type=part_type,
        seq=seq,
        content=content,
        call_id="root_call" if part_type == "agent_text" else None,
        root_call_id="root_call" if part_type == "agent_text" else None,
        started_at=datetime(2026, 4, 25, 12, 0, seq, tzinfo=timezone.utc),
        extra_metadata=extra_metadata or {},
    )


def test_timeline_replays_reflection_metadata_and_refinement_event():
    reflection_history = [
        {
            "attempt": 1,
            "max_attempts": 2,
            "outcome": "failed",
            "critique": "missed the ask",
        },
        {
            "attempt": 2,
            "max_attempts": 2,
            "outcome": "passed",
        },
    ]
    parts = [
        _part(part_id="user_1", part_type="user", seq=1, content="Question"),
        _part(
            part_id="refine_1",
            part_type="agent_text",
            seq=2,
            content="",
            extra_metadata={
                "content_type": "json",
                "event_type": "refinement",
                "show_in_timeline": False,
                "reflection_attempt": 1,
                "reflection_max_attempts": 2,
                "reflection_outcome": "failed",
                "reflection_reason": "missed the ask",
            },
        ),
        _part(
            part_id="agent_final",
            part_type="agent_text",
            seq=3,
            content="Final answer",
            extra_metadata={
                "reflection_outcome": "passed",
                "reflection_attempts": 2,
                "reflection_max_attempts": 2,
                "reflection_history": reflection_history,
                "reflection_forced_final": False,
                "reflection_rejected_count": 1,
            },
        ),
    ]

    messages = TimelineBuilder(parts, metrics=[]).build()

    assistant = next(message for message in messages if message["role"] == "assistant")
    assert assistant["content"] == "Final answer"
    assert assistant["metadata"]["reflection_outcome"] == "passed"
    assert assistant["metadata"]["reflection_attempts"] == 2
    assert assistant["metadata"]["reflection_history"] == reflection_history
    assert assistant["metadata"]["reflection_forced_final"] is False
    assert assistant["metadata"]["reflection_rejected_count"] == 1

    refinement = next(event for event in assistant["unifiedEvents"] if event["type"] == "refinement")
    assert refinement["content"] == {
        "reflection_attempt": 1,
        "reflection_max_attempts": 2,
        "reflection_outcome": "failed",
        "reflection_reason": "missed the ask",
    }
    assert refinement["metadata"]["show_in_timeline"] is False


def test_timeline_surfaces_forced_final_and_event_persist_failure():
    """A force-shipped failed answer surfaces the queryable summary
    signals — including ``reflection_event_persist_failed`` when a per-attempt
    refinement-event row was dropped — on the assistant message metadata.
    """
    parts = [
        _part(part_id="user_1", part_type="user", seq=1, content="Question"),
        _part(
            part_id="agent_final",
            part_type="agent_text",
            seq=2,
            content="Best-effort answer",
            extra_metadata={
                "reflection_outcome": "failed",
                "reflection_attempts": 2,
                "reflection_max_attempts": 2,
                "reflection_forced_final": True,
                "reflection_rejected_count": 2,
                "reflection_event_persist_failed": True,
                "reflection_history": [
                    {"attempt": 1, "max_attempts": 2, "outcome": "failed", "critique": "redo 1"},
                    {"attempt": 2, "max_attempts": 2, "outcome": "failed", "critique": "redo 2"},
                ],
            },
        ),
    ]

    messages = TimelineBuilder(parts, metrics=[]).build()

    assistant = next(message for message in messages if message["role"] == "assistant")
    metadata = assistant["metadata"]
    assert metadata["reflection_forced_final"] is True
    assert metadata["reflection_outcome"] == "failed"
    assert metadata["reflection_rejected_count"] == 2
    assert metadata["reflection_event_persist_failed"] is True
