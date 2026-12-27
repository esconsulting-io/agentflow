from typing import Any

from agentflow_core.artifacts import artifact
from agentflow_core.artifacts.inline_visuals import ChartContent, summarize_visual


@artifact(
    name="chart",
    label="Chart",
    icon="bar_chart",
    default_status="Ready",
    in_progress_status="Plotting",
    supports_streaming=False,
    display_mode="inline",
    content_schema=ChartContent,
    description=(
        "A native chart: line, bar, donut, scatter, bubble, heatmap, waterfall or beeswarm over a dataset, or a combo "
        "of bar, line and area series. Saved inline in the conversation."
    ),
    agent=["MainAgent", "DefaultSubAgent", "ResearchAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("chart", content)
