from typing import Any

from framework.artifacts import artifact
from framework.artifacts.inline_visuals import ChartContent, summarize_visual


@artifact(
    name="chart",
    label="Combined chart",
    icon="bar_chart",
    default_status="Ready",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    content_schema=ChartContent,
    description="Combine named bar, line and area series on one category axis. Saved inline in the conversation; load the assigned spec before authoring.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("chart", content)
