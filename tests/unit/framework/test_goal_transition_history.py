"""Goal transitions must replay into LLM history as byte-stable dated events.

The whole reason goal state moved out of a per-turn block is that a rebuilt
history has to render identical bytes on every future request. These tests hold
the two properties that makes true: a transition part replays as an ordinary
dated user-role message, and rebuilding the same parts twice is a fixed point.
"""

from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import pytest

from framework.database.base import SYSTEM_EVENT_PART_TYPE, ConversationPartData
from framework.goals.models import GoalRunData, GoalSnapshot
from framework.goals.transition_events import (
    GoalTransitionState,
    goal_state_digest,
    render_goal_state,
    render_goal_transition,
)
from framework.models.enums import MessageRole
from framework.services.system_events import SystemEventKind, build_system_event

pytestmark = pytest.mark.unit


def _goal(*, status: str = "in_progress", summary: str | None = None) -> GoalRunData:
    return GoalRunData(
        id="goal_1",
        conversation_id="conv_1",
        objective="Book a meeting with Contact A",
        status=status,
        version=1,
        current_summary=summary,
        created_at=datetime(2026, 4, 20, 9, 0, 0),
        updated_at=datetime(2026, 4, 20, 9, 0, 0),
    )


def _transition_content(
    *,
    event_type: str,
    before_status: str | None,
    after_status: str,
    summary: str | None = None,
) -> str:
    previous_state_digest = (
        goal_state_digest(
            render_goal_state(GoalTransitionState(snapshot=GoalSnapshot(goal=_goal(status=before_status))))
        )
        if before_status is not None
        else None
    )
    after = GoalTransitionState(snapshot=GoalSnapshot(goal=_goal(status=after_status, summary=summary)))
    rendered = render_goal_transition(event_type=event_type, previous_state_digest=previous_state_digest, after=after)
    assert rendered is not None
    return build_system_event(
        kind=SystemEventKind.GOAL_TRANSITION,
        trigger_display=rendered.trigger_display,
        body=rendered.body,
        attrs={"goal_id": "goal_1", "transition": event_type},
    ).content


def _goal_conversation_parts() -> list[ConversationPartData]:
    conversation_id = str(uuid4())
    started = "started"
    return [
        ConversationPartData(
            id=str(uuid4()),
            conversation_id=conversation_id,
            part_type="user",
            seq=1,
            content="please book the meeting",
            started_at=datetime(2026, 4, 20, 9, 0, 0),
        ),
        ConversationPartData(
            id="goal_transition_goal_1_1",
            conversation_id=conversation_id,
            part_type=SYSTEM_EVENT_PART_TYPE,
            seq=2,
            content=_transition_content(
                event_type="created",
                before_status=None,
                after_status="in_progress",
            ),
            extra_metadata={"show_in_history": True, "trigger_type": "goal_transition", "goal_event_sequence": 1},
            started_at=datetime(2026, 4, 20, 9, 0, 5),
        ),
        ConversationPartData(
            id=str(uuid4()),
            conversation_id=conversation_id,
            part_type="user",
            seq=3,
            content="any progress?",
            started_at=datetime(2026, 4, 21, 9, 0, 0),
        ),
        ConversationPartData(
            id="goal_transition_goal_1_2",
            conversation_id=conversation_id,
            part_type=SYSTEM_EVENT_PART_TYPE,
            seq=4,
            content=_transition_content(
                event_type="checkpointed",
                before_status="in_progress",
                after_status="waiting",
                summary=f"Outreach {started}; waiting on Contact A.",
            ),
            extra_metadata={"show_in_history": True, "trigger_type": "goal_transition", "goal_event_sequence": 2},
            started_at=datetime(2026, 4, 21, 9, 0, 5),
        ),
        ConversationPartData(
            id="goal_transition_goal_1_3",
            conversation_id=conversation_id,
            part_type=SYSTEM_EVENT_PART_TYPE,
            seq=5,
            content=_transition_content(
                event_type="checkpointed",
                before_status="waiting",
                after_status="completed",
            ),
            extra_metadata={"show_in_history": True, "trigger_type": "goal_transition", "goal_event_sequence": 3},
            started_at=datetime(2026, 4, 22, 9, 0, 5),
        ),
    ]


def _rebuild(parts: list[ConversationPartData]) -> list[dict]:
    from framework.agents.history_rebuilder import _HistoryRebuilder

    return _HistoryRebuilder(conversation_id="conv_1", parent_call_id=None, all_parts=parts).run()


def test_goal_transitions_replay_as_dated_user_role_history() -> None:
    history = _rebuild(_goal_conversation_parts())

    assert [message["role"] for message in history] == [MessageRole.USER] * 5
    assert '<sent_at utc="2026-04-20T09:00:05+00:00"/>' in history[1]["content"]
    assert '<goal_transition goal_id="goal_1" transition="created">' in history[1]["content"]
    assert "Goal started" in history[1]["content"]
    assert '<sent_at utc="2026-04-21T09:00:05+00:00"/>' in history[3]["content"]
    assert "Goal is waiting" in history[3]["content"]
    assert "Status: waiting" in history[3]["content"]
    assert '<sent_at utc="2026-04-22T09:00:05+00:00"/>' in history[4]["content"]
    assert "Goal completed" in history[4]["content"]
    # The newest transition is the current state, and the older ones stay put
    # as the goal's timeline rather than being rewritten.
    assert "Status: in_progress" in history[1]["content"]


def test_rebuilding_the_same_goal_history_twice_is_a_fixed_point() -> None:
    parts = _goal_conversation_parts()

    first = _rebuild(parts)
    second = _rebuild(parts)

    assert [message["content"] for message in first] == [message["content"] for message in second]


def test_transition_stamps_come_from_the_part_row_not_the_assembly_clock() -> None:
    parts = _goal_conversation_parts()

    history = _rebuild(parts)

    rendered_anchors = [message["content"].split('<sent_at utc="', 1)[1].split('"', 1)[0] for message in history]
    assert rendered_anchors == [part.started_at.isoformat() + "+00:00" for part in parts]


def test_completion_reaches_the_model_through_the_transition_event_not_the_card() -> None:
    """``goal_completed`` is ``show_in_history=False``; completion still lands.

    The completion card exists for the customer timeline and is deliberately
    invisible to the model, so if the transition event did not carry completion
    the model would finish a goal and never see that it had. These parts
    include the card exactly as ``_add_goal_completed_system_event`` writes it,
    and the rebuilt history must drop the card and keep the transition.
    """
    parts = _goal_conversation_parts()
    completion_card = build_system_event(
        kind=SystemEventKind.GOAL_COMPLETED,
        trigger_display="Goal completed in 2 days",
        body="Goal completed in 2 days\n\nObjective: Book a meeting with Contact A",
        attrs={"goal_id": "goal_1", "duration_seconds": 172_800},
        metadata={"goal_id": "goal_1", "duration_seconds": 172_800},
    )
    parts.append(
        ConversationPartData(
            id="goal_completed_goal_1",
            conversation_id=parts[0].conversation_id,
            part_type=SYSTEM_EVENT_PART_TYPE,
            seq=6,
            content=completion_card.content,
            extra_metadata=dict(completion_card.extra_metadata),
            started_at=datetime(2026, 4, 22, 9, 0, 10),
        )
    )

    history = _rebuild(parts)

    rendered = "\n".join(str(message["content"]) for message in history)
    assert "Goal completed in 2 days" not in rendered
    assert "<goal_completed" not in rendered
    # The transition event is what tells the model, and it carries the state.
    assert "Goal completed" in str(history[4]["content"])
    assert "Status: completed" in str(history[4]["content"])
