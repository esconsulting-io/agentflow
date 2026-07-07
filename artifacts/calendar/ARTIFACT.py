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
    description="Interactive calendar view of meetings and free/busy slots. Emit the <calendar> tag using tool results per your core UI instructions (which carry its full contract); use for availability, scheduling, and meeting overviews.",
    agent=["MainAgent", "MeetingsAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """
    **Calendar:** Use for multi-day schedules, availability views, and meeting overviews after calling calendar or
    availability tools.

    When a tool result includes a cache_id, emit the ref-backed calendar tag from the core UI instructions, for example
    `<calendar start_date="YYYY-MM-DD" end_date="YYYY-MM-DD" view="week" ref="CACHE_ID" />`. Without a cache_id,
    use the strict JSON calendar body described in the core instructions. Do not invent additional fields.
    """
    # Cache-ref / tool-result driven. The core UI prompt also carries the
    # inline calendar examples because this tag predates load_artifact_spec.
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
