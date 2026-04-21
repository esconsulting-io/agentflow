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
    description="An interactive calendar view loaded from a tool result.",
)
def summarize(content: dict[str, Any], _type: str) -> dict[str, Any]:
    # Cache-ref / tool-result driven — no LLM-emitted teaching prompt.
    meetings = content.get("meetings") or content.get("items") or []
    return {
        "meeting_count": len(meetings) if isinstance(meetings, list) else 0,
        "view": content.get("view"),
        "start_date": content.get("start_date"),
        "end_date": content.get("end_date"),
    }
