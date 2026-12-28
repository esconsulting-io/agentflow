from typing import Any

from agentflow_core.artifacts import artifact
from agentflow_core.artifacts.inline_visuals import SparklineContent, summarize_visual


@artifact(
    name="sparkline",
    label="Sparkline",
    icon="show_chart",
    default_status="Ready",
    in_progress_status="Plotting",
    supports_streaming=False,
    display_mode="inline",
    content_schema=SparklineContent,
    description="Show an ordered numeric trend as a standalone visual or an inline value with a tiny sparkline in a sentence.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("sparkline", content)
