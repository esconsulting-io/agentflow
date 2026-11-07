from typing import Any

from framework.artifacts import artifact
from framework.artifacts.inline_visuals import TimelineContent, summarize_visual


@artifact(
    name="timeline",
    label="Timeline",
    icon="timeline",
    default_status="Ready",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    content_schema=TimelineContent,
    description="Present dated events or explicit progress states. Saved inline in the conversation; load the assigned spec before authoring.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("timeline", content)
