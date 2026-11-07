from typing import Any

from framework.artifacts import artifact
from framework.artifacts.inline_visuals import HeatmapChartContent, summarize_visual


@artifact(
    name="heatmap_chart",
    label="Heatmap",
    icon="dashboard",
    default_status="Ready",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    content_schema=HeatmapChartContent,
    description="Show a measured grid across named categories. Saved inline in the conversation; load the assigned spec before authoring.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("heatmap_chart", content)
