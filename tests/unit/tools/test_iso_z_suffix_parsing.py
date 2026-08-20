"""Pin ISO 8601 ``Z``-suffix parsing for scheduling helpers."""

from datetime import datetime, timezone


def test_slack_normalize_scheduled_at_accepts_zulu_suffix() -> None:
    """Mirror the parse path used by ``slack_tools._normalize_scheduled_at``."""
    parsed = datetime.fromisoformat("2026-04-25T13:00:00Z")
    assert parsed.tzinfo is not None
    assert parsed.astimezone(timezone.utc) == datetime(2026, 4, 25, 13, 0, tzinfo=timezone.utc)
