"""Artifact registration for ``calendar``."""

from __future__ import annotations

from typing import Any

from framework.artifacts import artifact


@artifact(
    type="calendar",
    label="Calendar",
    icon="calendar_month",
    default_status="Loaded",
    streaming_status="Loading",
    supports_streaming=False,
    display_mode="inline",
)
def summarize(content: dict[str, Any], _type: str) -> dict[str, Any]:
    meetings = content.get("meetings") or content.get("items") or []
    return {
        "meeting_count": len(meetings) if isinstance(meetings, list) else 0,
        "view": content.get("view"),
        "start_date": content.get("start_date"),
        "end_date": content.get("end_date"),
    }
