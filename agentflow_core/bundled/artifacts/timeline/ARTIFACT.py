from typing import Any

from agentflow_core.artifacts import artifact
from agentflow_core.artifacts.inline_visuals import TimelineContent, summarize_visual


@artifact(
    name="timeline",
    label="Timeline",
    icon="timeline",
    default_status="Ready",
    in_progress_status="Organizing",
    supports_streaming=False,
    display_mode="inline",
    content_schema=TimelineContent,
    description="Present dated events or explicit progress states. Saved inline in the conversation.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("timeline", content)
