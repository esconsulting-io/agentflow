"""An authored workbook updated through the shared revision-checked artifact tools."""

from typing import Any

from framework.artifacts import StateAction, artifact
from framework.spreadsheets.engine import prepare_spreadsheet
from framework.spreadsheets.models import SpreadsheetContent


@artifact(
    name="spreadsheet",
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
    export_formats=("xlsx", "csv"),
    default_export_format="xlsx",
    description=(
        "Create and edit saved spreadsheets with multiple sheets and calculated Excel-style formulas. "
        "Present the spreadsheet artifact for XLSX requests. Its sidebar exports XLSX. "
        "Use save_as_file for an actual attachment or an explicitly requested separate chat download."
    ),
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Spreadsheet:** Create by emitting its `<spreadsheet>` tag after loading this artifact's spec."""
    return {"title": content.get("title", "Spreadsheet"), "subtitle": None}
