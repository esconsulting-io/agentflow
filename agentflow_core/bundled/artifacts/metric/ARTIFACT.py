from typing import Any

from agentflow_core.artifacts import artifact
from agentflow_core.artifacts.inline_visuals import MetricContent, summarize_visual


@artifact(
    name="metric",
    label="Metric",
    icon="insights",
    default_status="Ready",
    in_progress_status="Calculating",
    supports_streaming=False,
    display_mode="inline",
    content_schema=MetricContent,
    description="Aggregate a field of an authorized dataset into one metric. Saved inline in the conversation.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("metric", content)
