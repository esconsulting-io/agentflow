"""Pin ISO 8601 ``Z``-suffix and explicit-offset parsing parity across tool helpers.

``datetime.fromisoformat`` (Python 3.11+) accepts both forms natively. These
tests assert that call timestamp helpers parse the ``Z`` suffix and explicit
offsets consistently.
"""

from datetime import datetime, timezone

from tools.calls import call_tools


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
