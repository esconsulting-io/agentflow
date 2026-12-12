"""An on-demand clock read without changing the cached prompt prefix."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from framework import tool


@tool(
    label="Get Current Time",
    side_effects="none",
    group="Agent Capabilities",
    icon="clock",
    auth="service",
    supports_async=False,
    cache="never",
)
async def get_current_time(timezone: str = "UTC") -> dict[str, str]:
    """Read the current time, optionally in an IANA timezone such as America/New_York."""
    zone = ZoneInfo(timezone)
    now = datetime.now(UTC)
    return {"utc": now.isoformat(), "local": now.astimezone(zone).isoformat(), "timezone": timezone}
