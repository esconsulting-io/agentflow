from typing import Any

from framework.artifacts import artifact
from framework.artifacts.inline_visuals import WaterfallChartContent, summarize_visual


@artifact(
    name="waterfall_chart",
    label="Waterfall chart",
    icon="bar_chart",
    default_status="Ready",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    content_schema=WaterfallChartContent,
    description="Show how a starting value becomes a final value through signed steps. Saved inline in the conversation; load the assigned spec before authoring.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("waterfall_chart", content)
