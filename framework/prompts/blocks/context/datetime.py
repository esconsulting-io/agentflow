"""
Datetime context block - provides current date and time information.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def get_datetime_context(context: dict[str, Any] | None = None) -> str:  # noqa: ARG001
    """Generate a datetime block with current date and time information."""
    # Always use UTC for consistency and to avoid relying on server-local timezone.
    now = datetime.now(timezone.utc)
    datetime_info = {
        "timezone": "UTC",
        "current_date": now.strftime("%Y-%m-%d"),
        "current_time": now.strftime("%H:%M:%S"),
        "day_of_week": now.strftime("%A"),
        "month": now.strftime("%B"),
        "year": now.strftime("%Y"),
        "iso_datetime": now.isoformat(),
    }

    section = "<datetime>\n"
    for key, value in datetime_info.items():
        section += f"  {key.replace('_', ' ').capitalize()}: {value}\n"
    section += "</datetime>"
    return section


__all__ = ["get_datetime_context"]
