from typing import Any

from agentflow_core.artifacts import artifact
from agentflow_core.artifacts.inline_visuals import KpiCardContent, summarize_visual


@artifact(
    name="kpi_card",
    label="KPI cards",
    icon="dashboard",
    default_status="Ready",
    in_progress_status="Calculating",
    supports_streaming=False,
    display_mode="inline",
    content_schema=KpiCardContent,
    description="Present measured dashboard values with explicitly supplied changes or targets. Saved inline in the conversation.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("kpi_card", content)
