from typing import Any

from framework.artifacts import artifact
from framework.artifacts.inline_visuals import DonutChartContent, summarize_visual


@artifact(
    name="donut_chart",
    label="Donut chart",
    icon="pie_chart",
    default_status="Ready",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    content_schema=DonutChartContent,
    description="Show category shares of a measured total. Saved inline in the conversation; load the assigned spec before authoring.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("donut_chart", content)
