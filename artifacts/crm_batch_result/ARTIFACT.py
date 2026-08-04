from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from framework.artifacts import artifact
from framework.tools.result_summarizers import register_cached_tool


class CrmBatchSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    requested: int = Field(ge=2, le=200)
    succeeded: int = Field(ge=0, le=200)
    with_issues: int = Field(ge=0, le=200)
    failed: int = Field(ge=0, le=200)
    outcome_unknown: int = Field(ge=0, le=200)

    @model_validator(mode="after")
    def validate_counts(self) -> "CrmBatchSummary":
        if self.succeeded + self.with_issues + self.failed + self.outcome_unknown != self.requested:
            raise ValueError("batch summary counts must add up to requested")
        return self


class CrmBatchResultRow(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    index: int = Field(ge=0)
    ok: bool
    syncly_persisted: bool | None
    outcome_unknown: bool
    id: str = Field(min_length=1)
    error: str | None = None
    name: str | None = None
    fields: dict[str, JsonValue]
    search_index_success: bool | None
    crm_writeback_partial: bool | None

    @field_validator("id", "error", "name")
    @classmethod
    def validate_exact_strings(cls, value: str | None) -> str | None:
        if value is not None and (not value or value != value.strip()):
            raise ValueError("batch result strings must be non-empty and exact")
        return value

    @model_validator(mode="after")
    def validate_outcome(self) -> "CrmBatchResultRow":
        if self.ok:
            if (
                self.outcome_unknown
                or self.error is not None
                or self.syncly_persisted is not True
                or self.search_index_success is not True
            ):
                raise ValueError("successful batch rows require confirmed Syncly and search outcomes")
        elif self.error is None:
            raise ValueError("unsuccessful batch rows require an exact error")
        elif self.outcome_unknown and self.syncly_persisted is False:
            raise ValueError("unknown batch rows cannot report failed Syncly persistence")
        elif not self.outcome_unknown and self.syncly_persisted is None:
            raise ValueError("known batch failures require an exact Syncly persistence outcome")
        return self


class CrmBatchResultContent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    success: bool
    operation: Literal["create", "update", "delete"]
    object_type: Literal["accounts", "contacts", "opportunities"]
    summary: CrmBatchSummary
    results: list[CrmBatchResultRow] = Field(min_length=2, max_length=200)
    cache_id: str | None = Field(default=None, alias="_cache_id")

    @field_validator("cache_id")
    @classmethod
    def validate_cache_id(cls, value: str | None) -> str | None:
        if value is not None and (not value or value != value.strip()):
            raise ValueError("_cache_id must be a non-empty exact string")
        return value

    @model_validator(mode="after")
    def validate_rows(self) -> "CrmBatchResultContent":
        if len(self.results) != self.summary.requested:
            raise ValueError("batch result must contain one row per requested record")
        if [row.index for row in self.results] != list(range(self.summary.requested)):
            raise ValueError("batch result rows must remain in submitted order")
        succeeded = sum(row.ok for row in self.results)
        with_issues = sum(
            not row.ok and not row.outcome_unknown and row.syncly_persisted is True for row in self.results
        )
        failed = sum(not row.ok and not row.outcome_unknown and row.syncly_persisted is False for row in self.results)
        outcome_unknown = sum(row.outcome_unknown for row in self.results)
        if (
            succeeded != self.summary.succeeded
            or with_issues != self.summary.with_issues
            or failed != self.summary.failed
            or outcome_unknown != self.summary.outcome_unknown
            or self.success != (succeeded == self.summary.requested)
        ):
            raise ValueError("batch summary must match the per-record results")
        return self


@artifact(
    artifact_type="crm_batch_result",
    label="Batch CRM changes",
    icon="table_cells",
    description=(
        "Per-record results of a batch create/update/delete of Syncly records; reference a batch tool cache_id, "
        "never author rows by hand."
    ),
    content_schema=CrmBatchResultContent,
    display_mode="panel",
    agent=["MainAgent", "RecordsAgent"],
)
def summarize(result: dict[str, Any]) -> dict[str, Any]:
    summary = result.get("summary") if isinstance(result.get("summary"), dict) else {}
    requested = summary.get("requested", 0)
    succeeded = summary.get("succeeded", 0)
    with_issues = summary.get("with_issues", 0)
    failed = summary.get("failed", 0)
    outcome_unknown = summary.get("outcome_unknown", 0)
    operation = result.get("operation")
    object_type = result.get("object_type")
    results = result.get("results")

    requested = requested if isinstance(requested, int) and requested >= 0 else 0
    succeeded = succeeded if isinstance(succeeded, int) and succeeded >= 0 else 0
    with_issues = with_issues if isinstance(with_issues, int) and with_issues >= 0 else 0
    failed = failed if isinstance(failed, int) and failed >= 0 else 0
    outcome_unknown = outcome_unknown if isinstance(outcome_unknown, int) and outcome_unknown >= 0 else 0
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
        "subtitle": (
            "No results yet"
            if requested == 0
            else f"{outcome_unknown} need verification"
            if outcome_unknown
            else f"{with_issues} with issues"
            if with_issues
            else f"{failed} failed"
            if failed
            else "all succeeded"
        ),
        "operation": operation or None,
        "object_type": object_type or None,
        "summary": {
            "requested": requested,
            "succeeded": succeeded,
            "with_issues": with_issues,
            "failed": failed,
            "outcome_unknown": outcome_unknown,
        },
        "failed_preview": failed_preview,
    }


for _tool_name in ("batch_create_records", "batch_update_records", "batch_delete_records"):
    register_cached_tool(tool_name=_tool_name, summarizer=summarize)
