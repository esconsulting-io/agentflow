from typing import Any

from framework.artifacts import artifact
from framework.artifacts.inline_visuals import BarChartContent, summarize_visual


@artifact(
    name="bar_chart",
    label="Bar chart",
    icon="bar_chart",
    default_status="Ready",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    content_schema=BarChartContent,
    description="Compare categories with bars. Saved inline in the conversation; load the assigned spec before authoring.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("bar_chart", content)
