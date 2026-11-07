from typing import Any

from framework.artifacts import artifact
from framework.artifacts.inline_visuals import BubbleChartContent, summarize_visual


@artifact(
    name="bubble_chart",
    label="Bubble chart",
    icon="show_chart",
    default_status="Ready",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    content_schema=BubbleChartContent,
    description="Show paired observations with a numeric size dimension. Saved inline in the conversation; load the assigned spec before authoring.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("bubble_chart", content)
