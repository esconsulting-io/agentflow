from typing import Any

from framework.artifacts import artifact
from framework.artifacts.inline_visuals import YouTubeVideoContent, summarize_visual


@artifact(
    name="youtube_video",
    label="YouTube video",
    icon="youtube",
    default_status="Ready",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    content_schema=YouTubeVideoContent,
    description="Embed one identified YouTube video without fetching provider metadata. Saved inline in the conversation; load the assigned spec before authoring.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("youtube_video", content)
