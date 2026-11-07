from typing import Any

from framework.artifacts import artifact
from framework.artifacts.inline_visuals import LineChartContent, summarize_visual


@artifact(
    name="line_chart",
    label="Line chart",
    icon="show_chart",
    default_status="Ready",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    content_schema=LineChartContent,
    description="A trend chart over named dataset series. Saved inline in the conversation; load the assigned spec before authoring.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("line_chart", content)
