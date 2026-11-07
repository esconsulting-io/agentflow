from typing import Any

from framework.artifacts import artifact
from framework.artifacts.inline_visuals import KpiCardContent, summarize_visual


@artifact(
    name="kpi_card",
    label="KPI cards",
    icon="dashboard",
    default_status="Ready",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    content_schema=KpiCardContent,
    description="Present measured dashboard values with explicitly supplied changes or targets. Saved inline in the conversation; load the assigned spec before authoring.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("kpi_card", content)
