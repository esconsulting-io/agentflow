"""A turn's ``<local_date>`` block carries the user's calendar date, not the UTC date.

Turn anchors are UTC (``<sent_at utc>``). Late evening in the Americas is already the next UTC day, and models then
dated "tomorrow" / "Friday" a day late (Contoso task journeys, about 50% of runs after midnight UTC). Each turn states
the calendar date in the requester's timezone.
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from framework.execution.request_preparation import render_local_date_context

pytestmark = pytest.mark.integration


def test_local_date_follows_the_users_timezone_on_both_sides_of_utc() -> None:
    now = datetime.now(UTC)
    # Kiritimati (UTC+14) and Pago Pago (UTC-11) are on different calendar days for most of every UTC day.
    for zone in ("Pacific/Kiritimati", "Pacific/Pago_Pago", "America/New_York"):
        local = now.astimezone(ZoneInfo(zone)).date()
        assert render_local_date_context(zone, eval_environment=None) == (
            f'<local_date timezone="{zone}">{local.strftime("%A")}, {local.isoformat()}</local_date>'
        ), zone


def test_an_unknown_timezone_renders_no_date() -> None:
    assert render_local_date_context("Mars/Olympus_Mons", eval_environment=None) is None
