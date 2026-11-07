from typing import Any

from framework.artifacts import artifact
from framework.artifacts.inline_visuals import ScatterChartContent, summarize_visual


@artifact(
    name="scatter_chart",
    label="Scatter chart",
    icon="show_chart",
    default_status="Ready",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    content_schema=ScatterChartContent,
    description="Show paired numeric observations. Saved inline in the conversation; load the assigned spec before authoring.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("scatter_chart", content)
