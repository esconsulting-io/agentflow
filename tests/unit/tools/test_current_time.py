from datetime import UTC, datetime, timedelta
from importlib import import_module
from zoneinfo import ZoneInfoNotFoundError

import pytest

clock = import_module("framework.first_party.builtins.current_time")


async def test_clock_reads_again_after_time_advances_and_preserves_timezone(monkeypatch):
    instant = datetime(2026, 12, 1, 15, tzinfo=UTC)

    class Clock:
        @staticmethod
        def now(zone):
            return instant.astimezone(zone)

    monkeypatch.setattr(clock, "datetime", Clock)
    assert await clock.get_current_time.func("America/New_York") == {
        "utc": "2026-12-01T15:00:00+00:00",
        "local": "2026-12-01T10:00:00-05:00",
        "timezone": "America/New_York",
    }
    instant += timedelta(minutes=45)
    assert (await clock.get_current_time.func())["utc"] == "2026-12-01T15:45:00+00:00"
    with pytest.raises(ZoneInfoNotFoundError):
        await clock.get_current_time.func("Not/A_Zone")
