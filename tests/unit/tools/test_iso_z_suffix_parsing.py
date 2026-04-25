"""Pin ISO 8601 ``Z``-suffix and explicit-offset parsing parity across tool helpers.

``datetime.fromisoformat`` (Python 3.11+) accepts both forms natively. These
tests assert that meeting and call timestamp helpers produce identical
durations and formatted fields whether the timestamp ends in ``Z`` or in an
explicit ``+00:00`` offset.
"""

from datetime import datetime, timezone

from tools.calls import call_tools
from tools.meetings import meetings_tools


def test_format_meeting_handles_zulu_suffix_and_offset_identically() -> None:
    zulu = {
        "uuid": "m1",
        "name": "Sync",
        "startDateTime": "2026-04-25T13:00:00Z",
        "endDateTime": "2026-04-25T13:30:00Z",
    }
    offset = {
        "uuid": "m1",
        "name": "Sync",
        "startDateTime": "2026-04-25T13:00:00+00:00",
        "endDateTime": "2026-04-25T13:30:00+00:00",
    }

    formatted_zulu = meetings_tools._format_meeting(zulu)
    formatted_offset = meetings_tools._format_meeting(offset)

    assert formatted_zulu["duration_min"] == 30
    assert formatted_offset["duration_min"] == 30
    assert formatted_zulu["date"] == formatted_offset["date"] == "2026-04-25"
    assert formatted_zulu["day"] == formatted_offset["day"]
    assert formatted_zulu["time"] == formatted_offset["time"]


def test_format_meeting_parses_fractional_zulu_timestamps() -> None:
    meeting = {
        "uuid": "m2",
        "name": "Standup",
        "startDateTime": "2026-04-25T13:00:00.500000Z",
        "endDateTime": "2026-04-25T13:15:30.250000Z",
    }

    formatted = meetings_tools._format_meeting(meeting)

    assert formatted["duration_min"] == 15
    assert formatted["date"] == "2026-04-25"


def test_call_duration_handles_zulu_suffix() -> None:
    """``_extract_result`` parses ``Z``-suffixed ``startedAt`` / ``endedAt``."""
    call_data = {
        "id": "call-1",
        "startedAt": "2026-04-25T13:00:00Z",
        "endedAt": "2026-04-25T13:01:30Z",
        "endedReason": "customer-ended-call",
        "summary": "",
    }

    outcome = call_tools._extract_result(call_data)

    assert outcome["duration_seconds"] == 90
    assert outcome["call_id"] == "call-1"


def test_call_duration_matches_between_zulu_and_offset() -> None:
    zulu = {
        "id": "c1",
        "startedAt": "2026-04-25T13:00:00Z",
        "endedAt": "2026-04-25T13:00:45Z",
        "endedReason": "customer-ended-call",
    }
    offset = {
        "id": "c1",
        "startedAt": "2026-04-25T13:00:00+00:00",
        "endedAt": "2026-04-25T13:00:45+00:00",
        "endedReason": "customer-ended-call",
    }

    assert call_tools._extract_result(zulu)["duration_seconds"] == 45
    assert call_tools._extract_result(offset)["duration_seconds"] == 45


def test_slack_normalize_scheduled_at_accepts_zulu_suffix() -> None:
    """Mirror the parse path used by ``slack_tools._normalize_scheduled_at``."""
    parsed = datetime.fromisoformat("2026-04-25T13:00:00Z")
    assert parsed.tzinfo is not None
    assert parsed.astimezone(timezone.utc) == datetime(2026, 4, 25, 13, 0, tzinfo=timezone.utc)
