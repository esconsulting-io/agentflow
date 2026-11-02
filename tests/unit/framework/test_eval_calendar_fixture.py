"""Fixture working hours must match the business clock used to judge calendar answers."""

from types import SimpleNamespace

import pytest

from scripts.eval.meeting_catalog_objects import _free_slots


@pytest.mark.parametrize(
    "day,offset,first_end,second_start",
    [
        ("2026-07-16", "-04:00", "11:00", "12:00"),
        ("2026-01-15", "-05:00", "10:00", "11:00"),
    ],
)
def test_fixture_working_hours_use_local_time_and_cut_out_actual_busy_time(day, offset, first_end, second_start):
    """UTC work hours previously marked New York afternoons busy/free at the wrong times."""
    calendar = SimpleNamespace(
        working_hours={"start": "09:00", "end": "17:00", "days": ["thu"]},
        horizon={"start": day, "end": day},
        meetings=[
            {
                "start": f"{day}T15:00:00+00:00",
                "end": f"{day}T16:00:00+00:00",
                "attendees": [{"email": "alex@example.com", "rsvp": "accepted"}],
            }
        ],
    )
    assert _free_slots(calendar, ["alex@example.com"]) == [
        {"start": f"{day}T09:00:00{offset}", "end": f"{day}T{first_end}:00{offset}"},
        {"start": f"{day}T{second_start}:00{offset}", "end": f"{day}T17:00:00{offset}"},
    ]
