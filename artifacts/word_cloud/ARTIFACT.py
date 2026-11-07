from typing import Any

from framework.artifacts import artifact
from framework.artifacts.inline_visuals import WordCloudContent, summarize_visual


@artifact(
    name="word_cloud",
    label="Word cloud",
    icon="cloud",
    default_status="Ready",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    content_schema=WordCloudContent,
    description="Present explicitly supplied words and weights. Saved inline in the conversation; load the assigned spec before authoring.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("word_cloud", content)
