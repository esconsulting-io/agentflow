from unittest.mock import AsyncMock

import pytest

from framework.models.executable import Event
from framework.services import agent_chat_runtime


@pytest.mark.asyncio
async def test_completed_root_terminal_event_carries_budget_warning() -> None:
    event = Event.end(call_id="root", root_call_id="root", result="answer")

    class Sink:
        def __init__(self) -> None:
            self.events = []

        async def publish(self, value) -> None:
            self.events.append(value)

        async def finish(self) -> None:
            return None

    sink = Sink()
    await agent_chat_runtime.consume_agent_chat_stream(
        event_generator=_events(event),
        sink=sink,
        conversation_id="conversation",
        user_id="user",
        tenant_name="tenant",
        agent_id=None,
        root_call_id="root",
        lock_lease=None,
        conversation_run_id=None,
        schedule_memory=False,
        finish_run_func=AsyncMock(),
        record_markers_func=AsyncMock(),
        review_goal_after_run_func=AsyncMock(),
        budget_warning_func=AsyncMock(
            return_value={
                "scope": "tenant",
                "remaining_percent": 4.0,
                "period": "month",
                "period_resets_at": "2026-09-01T00:00:00+00:00",
                "action_id": "cost_budget",
            }
        ),
    )

    assert sink.events[0].content["budget_warning"]["scope"] == "tenant"


async def _events(*events):
    for event in events:
        yield event
