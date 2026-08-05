"""Regression: refinement-event part metadata must not leak into the
assistant message's flat metadata. Refinement events use singular keys
(reflection_attempt, reflection_reason); the final text part uses a plural-key
summary (reflection_attempts). Overlaying the singular keys on top of the
summary produces contradictory state like reflection_outcome=passed alongside
reflection_reason from an earlier rejected attempt.
"""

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
        conversation_id="conv_reflection_leak",
        part_type=part_type,
        seq=seq,
        content=content,
        call_id="root_call" if part_type == "agent_text" else None,
        root_call_id="root_call" if part_type == "agent_text" else None,
        started_at=datetime(2026, 4, 25, 12, 0, seq, tzinfo=timezone.utc),
        extra_metadata=extra_metadata or {},
    )


def test_rejected_refinement_metadata_does_not_leak_into_assistant_message():
    """Rejected attempt's singular keys must not appear in the assistant metadata
    when the final attempt passes.
    """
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
            "critique": "",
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
            },
        ),
    ]

    messages = TimelineBuilder(parts, metrics=[]).build()
    assistant = next(message for message in messages if message["role"] == "assistant")
    md = assistant["metadata"]

    # Plural-key summary survives.
    assert md["reflection_outcome"] == "passed"
    assert md["reflection_attempts"] == 2
    assert md["reflection_history"] == reflection_history
    assert md["reflection_forced_final"] is False

    # Singular per-attempt keys from the rejected refinement event must NOT
    # leak through. Critique from the rejected attempt must NOT contradict the
    # passed summary.
    assert "reflection_attempt" not in md, (
        f"singular reflection_attempt leaked from refinement event: {md.get('reflection_attempt')!r}"
    )
    assert "reflection_reason" not in md, (
        f"reflection_reason leaked from rejected attempt despite passed outcome: {md.get('reflection_reason')!r}"
    )

    # The refinement event still appears in unifiedEvents with its singular keys
    # (that's where they belong).
    refinement = next(event for event in assistant["unifiedEvents"] if event["type"] == "refinement")
    assert refinement["content"]["reflection_attempt"] == 1
    assert refinement["content"]["reflection_reason"] == "missed the ask"


def test_forced_final_keeps_reason_from_summary_not_event():
    """When the final attempt itself fails (forced final), the summary
    metadata legitimately carries reflection_reason. The summary's reason must
    win over any earlier rejected attempt's reason.
    """
    reflection_history = [
        {
            "attempt": 1,
            "max_attempts": 2,
            "outcome": "failed",
            "critique": "old critique",
        },
        {
            "attempt": 2,
            "max_attempts": 2,
            "outcome": "failed",
            "critique": "latest critique",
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
                "reflection_reason": "old critique",
            },
        ),
        _part(
            part_id="agent_final",
            part_type="agent_text",
            seq=3,
            content="Final answer",
            extra_metadata={
                "reflection_outcome": "failed",
                "reflection_attempts": 2,
                "reflection_max_attempts": 2,
                "reflection_history": reflection_history,
                "reflection_forced_final": True,
                "reflection_reason": "latest critique",
            },
        ),
    ]

    messages = TimelineBuilder(parts, metrics=[]).build()
    assistant = next(message for message in messages if message["role"] == "assistant")
    md = assistant["metadata"]

    assert md["reflection_forced_final"] is True
    assert md["reflection_attempts"] == 2
    assert md["reflection_reason"] == "latest critique"
    # singular per-attempt key still must not leak
    assert "reflection_attempt" not in md
