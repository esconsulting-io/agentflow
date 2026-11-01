"""An authored workbook updated through the shared revision-checked artifact tools."""

from typing import Any

from framework.artifacts import StateAction, artifact
from framework.spreadsheets.engine import prepare_spreadsheet
from framework.spreadsheets.models import SpreadsheetContent


@artifact(
    artifact_type="spreadsheet",
    label="Spreadsheet",
    icon="table_cells",
    default_status="Ready",
    in_progress_status="Calculating",
    supports_streaming=False,
    display_mode="panel",
    actions={
        "viewed": StateAction(timestamp_key="viewed_at"),
        "downloaded": StateAction(timestamp_key="downloaded_at"),
    },
    content_schema=SpreadsheetContent,
    derived_content_keys=("calculation",),
    content_preparer=prepare_spreadsheet,
    export_formats=("xlsx",),
    default_export_format="xlsx",
    description="A multi-sheet workbook with calculated Excel-style formulas and XLSX downloads. Use shared read_artifact/update_artifact tools to update the same open workbook.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Spreadsheet:** Create using create_artifact after loading this artifact's spec."""
    return {"title": content.get("title", "Spreadsheet"), "subtitle": None}
