from typing import Any

from framework.artifacts import artifact
from framework.artifacts.inline_visuals import TableContent, summarize_visual


@artifact(
    name="table",
    label="Table",
    icon="table_cells",
    default_status="Ready",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    content_schema=TableContent,
    description="Present general structured data rows; not an editable CRM records table. Saved inline in the conversation; load the assigned spec before authoring.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("table", content)
