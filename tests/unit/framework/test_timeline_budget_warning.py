from datetime import datetime, timezone

import pytest

from framework.database.base import AGENT_TEXT_PART_TYPE, ConversationPartData
from framework.services.timeline_service import TimelineBuilder

pytestmark = [pytest.mark.unit]


def test_timeline_attaches_viewer_budget_warning_to_the_assistant_turn() -> None:
    part = ConversationPartData(
        id="assistant-1",
        conversation_id="conversation-1",
        part_type=AGENT_TEXT_PART_TYPE,
        seq=2,
        content="Here is the answer.",
        call_id="root-1",
        root_call_id="root-1",
        status="completed",
        started_at=datetime(2026, 8, 18, 12, tzinfo=timezone.utc),
        completed_at=datetime(2026, 8, 18, 12, tzinfo=timezone.utc),
    )
    warning = {
        "scope": "tenant",
        "remaining_percent": 4.2,
        "period": "month",
        "period_resets_at": "2026-09-01T00:00:00+00:00",
        "action_id": "cost_budget",
    }

    messages = TimelineBuilder(
        [
            ConversationPartData(
                id="user-1",
                conversation_id="conversation-1",
                part_type="user",
                seq=1,
                content="What should I know?",
            ),
            part,
        ],
        metrics=[],
        budget_warnings_by_part_id={part.id: warning},
    ).build()

    assistant = next(message for message in messages if message["role"] == "assistant")
    assert assistant["metadata"]["budget_warning"] == warning
