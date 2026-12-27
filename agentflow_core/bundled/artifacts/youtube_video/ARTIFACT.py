from typing import Any

from agentflow_core.artifacts import artifact
from agentflow_core.artifacts.inline_visuals import YouTubeVideoContent, summarize_visual


@artifact(
    name="youtube_video",
    label="YouTube video",
    icon="youtube",
    default_status="Ready",
    in_progress_status="Preparing",
    supports_streaming=False,
    display_mode="inline",
    content_schema=YouTubeVideoContent,
    description="Embed one identified YouTube video without fetching provider metadata. Saved inline in the conversation.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("youtube_video", content)
