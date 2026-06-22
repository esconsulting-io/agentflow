from datetime import datetime, timezone

import pytest

from framework.database.base import ConversationPartData
from framework.services.timeline_service import TimelineBuilder

pytestmark = [pytest.mark.unit]


def _system_event_part(
    *,
    part_id: str,
    trigger_type: str,
    trigger_display: str,
) -> ConversationPartData:
    return ConversationPartData(
        id=part_id,
        conversation_id="conv_goal",
        part_type="system_event",
        seq=1,
        content="<system_events>Goal completed</system_events>",
        started_at=datetime(2026, 6, 22, 12, 0, tzinfo=timezone.utc),
        extra_metadata={
            "trigger_type": trigger_type,
            "trigger_display": trigger_display,
        },
    )


def test_goal_completed_system_event_surfaces_as_chat_timeline_event() -> None:
    messages = TimelineBuilder(
        [
            _system_event_part(
                part_id="goal_completed_goal_1",
                trigger_type="goal_completed",
                trigger_display="Goal completed in 7 minutes",
            )
        ],
        metrics=[],
    ).build()

    assert messages == [
        {
            "type": "event",
            "id": "goal_completed_goal_1",
            "role": "event",
            "content": "Goal completed in 7 minutes",
            "timestamp": 1782129600000,
            "seq": 1,
            "metadata": {"trigger_type": "goal_completed"},
        }
    ]
