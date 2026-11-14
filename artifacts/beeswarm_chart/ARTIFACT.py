from typing import Any

from framework.artifacts import artifact
from framework.artifacts.inline_visuals import BeeswarmChartContent, summarize_visual


@artifact(
    name="beeswarm_chart",
    label="Beeswarm chart",
    icon="show_chart",
    default_status="Ready",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    content_schema=BeeswarmChartContent,
    description="Show how one value is distributed across many points in each category. Saved inline in the conversation; load the assigned spec before authoring.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("beeswarm_chart", content)
