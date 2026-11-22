"""The real MainAgent's ``<current_user>`` block carries the user's local date, not the UTC date.

Turn anchors are UTC (``<sent_at utc>``). Late evening in the Americas is already the next UTC day, and models then
dated "tomorrow" / "Friday" a day late (Contoso task journeys, about 50% of runs after midnight UTC). The block now
states the calendar date in the requester's timezone.
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from agents.main_agent import MainAgent
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext

pytestmark = pytest.mark.integration


def _current_user(timezone: str) -> str:
    block = MainAgent()._build_session_context_block(
        RuntimeContext(
            memory_enabled=True,
            agent_invocation_mode=AgentInvocationMode.DIRECT,
            user_name="Ada",
            user_timezone=timezone,
        )
    )
    assert block is not None
    return block


def test_local_date_follows_the_users_timezone_on_both_sides_of_utc() -> None:
    now = datetime.now(UTC)
    # Kiritimati (UTC+14) and Pago Pago (UTC-11) are on different calendar days for most of every UTC day.
    for zone in ("Pacific/Kiritimati", "Pacific/Pago_Pago", "America/New_York"):
        local = now.astimezone(ZoneInfo(zone)).date()
        block = _current_user(zone)
        assert f"Timezone: {zone}" in block
        assert f"Local date: {local.strftime('%A')}, {local.isoformat()}" in block, zone


def test_an_unknown_timezone_keeps_the_block_without_a_date() -> None:
    block = _current_user("Mars/Olympus_Mons")
    assert "Timezone: Mars/Olympus_Mons" in block
    assert "Local date:" not in block
