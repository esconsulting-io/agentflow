from typing import Any

from framework.artifacts import artifact
from framework.artifacts.inline_visuals import MetricContent, summarize_visual


@artifact(
    name="metric",
    label="Metric",
    icon="insights",
    default_status="Ready",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    content_schema=MetricContent,
    description="Aggregate a field of an authorized dataset into one metric. Saved inline in the conversation; load the assigned spec before authoring.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("metric", content)
