from typing import Any

from agentflow_core.artifacts import artifact
from agentflow_core.artifacts.inline_visuals import TableContent, summarize_visual


@artifact(
    name="table",
    label="Table",
    icon="table_cells",
    default_status="Ready",
    in_progress_status="Preparing",
    supports_streaming=False,
    display_mode="inline",
    content_schema=TableContent,
    description="Present general structured data rows; not an editable CRM records table. Saved inline in the conversation.",
    agent=["MainAgent", "DefaultSubAgent", "ResearchAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("table", content)
