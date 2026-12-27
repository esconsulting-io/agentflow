from typing import Any

from agentflow_core.artifacts import artifact
from agentflow_core.artifacts.inline_visuals import WordCloudContent, summarize_visual


@artifact(
    name="word_cloud",
    label="Word cloud",
    icon="cloud",
    default_status="Ready",
    in_progress_status="Generating",
    supports_streaming=False,
    display_mode="inline",
    content_schema=WordCloudContent,
    description="Present explicitly supplied words and weights. Saved inline in the conversation.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("word_cloud", content)
