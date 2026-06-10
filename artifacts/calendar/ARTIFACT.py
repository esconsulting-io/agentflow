from typing import Any

from framework.artifacts import artifact


@artifact(
    artifact_type="calendar",
    label="Calendar",
    icon="calendar_month",
    default_status="Loaded",
    in_progress_status="Loading",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    description="An interactive calendar view loaded from a tool result.",
    agent=["MainAgent", "MeetingsAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    # Cache-ref / tool-result driven — no LLM-emitted teaching prompt.
    meetings = content.get("meetings") or content.get("items") or []
    meeting_count = len(meetings) if isinstance(meetings, list) else 0
    start = content.get("start_date")
    end = content.get("end_date")
    if start and end:
        subtitle = f"{start} – {end}"
    elif start:
        subtitle = str(start)
    else:
        subtitle = f"{meeting_count} meeting{'s' if meeting_count != 1 else ''}"
    return {
        "title": "Calendar",
        "subtitle": subtitle,
        "meeting_count": meeting_count,
        "view": content.get("view"),
        "start_date": start,
        "end_date": end,
    }
