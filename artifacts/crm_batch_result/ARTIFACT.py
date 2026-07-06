from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from framework.artifacts import artifact
from framework.tools.result_summarizers import ALWAYS_CACHE, register_cached_tool


class CrmBatchSummary(BaseModel):
    model_config = ConfigDict(extra="ignore")

    requested: int = Field(default=0, ge=0)
    succeeded: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)


class CrmBatchResultRow(BaseModel):
    model_config = ConfigDict(extra="ignore")

    index: int = Field(default=0, ge=0)
    ok: bool = False
    id: str | None = None
    error: str | None = None
    name: str | None = None
    fields: dict[str, Any] | None = None


class CrmBatchResultContent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    operation: str = ""
    object_type: str = ""
    summary: CrmBatchSummary = Field(default_factory=CrmBatchSummary)
    results: list[CrmBatchResultRow] = Field(default_factory=list)


@artifact(
    artifact_type="crm_batch_result",
    label="Batch CRM changes",
    icon="table_cells",
    description=(
        "Per-record results of a batch create/update/delete of Syncly records; reference a batch tool cache_id, "
        "never author rows by hand."
    ),
    content_schema=CrmBatchResultContent,
    display_mode="canvas",
    agent=["MainAgent", "RecordsAgent"],
)
def summarize(result: dict[str, Any]) -> dict[str, Any]:
    summary = result.get("summary") if isinstance(result.get("summary"), dict) else {}
    requested = summary.get("requested", 0)
    succeeded = summary.get("succeeded", 0)
    failed = summary.get("failed", 0)
    operation = result.get("operation")
    object_type = result.get("object_type")
    results = result.get("results")

    requested = requested if isinstance(requested, int) and requested >= 0 else 0
    succeeded = succeeded if isinstance(succeeded, int) and succeeded >= 0 else 0
    failed = failed if isinstance(failed, int) and failed >= 0 else 0
    operation = operation if isinstance(operation, str) else ""
    object_type = object_type if isinstance(object_type, str) else ""
    rows = results if isinstance(results, list) else []

    verb = {"create": "Created", "update": "Updated", "delete": "Deleted"}.get(operation, "Processed")
    failed_preview = [
        {key: value for key, value in row.items() if value is not None}
        for row in rows
        if isinstance(row, dict) and row.get("ok") is False
    ][:10]
    title = "Batch CRM changes" if requested == 0 else f"{verb} {succeeded} of {requested} {object_type or 'records'}"
    return {
        "title": title,
        "subtitle": "No results yet" if requested == 0 else (f"{failed} failed" if failed else "all succeeded"),
        "operation": operation or None,
        "object_type": object_type or None,
        "summary": {"requested": requested, "succeeded": succeeded, "failed": failed},
        "failed_preview": failed_preview,
    }


for _tool_name in ("batch_create_records", "batch_update_records", "batch_delete_records"):
    register_cached_tool(tool_name=_tool_name, summarizer=summarize, cache_threshold=ALWAYS_CACHE)
