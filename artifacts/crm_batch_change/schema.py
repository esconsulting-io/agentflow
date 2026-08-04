import json
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from artifacts.crm_change.schema import CrmFieldChange
from tools.records.batch_contract import BATCH_MAX_FIELD_WRITES, BATCH_MAX_ITEMS, BATCH_MIN_ITEMS


class CrmBatchFieldChange(CrmFieldChange):
    field_id: str = Field(default=cast(str, ...), min_length=1)


class CrmBatchChangeRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_id: str = Field(min_length=1)
    record_name: str = Field(min_length=1)
    changes: list[CrmBatchFieldChange] = Field(min_length=1, max_length=BATCH_MAX_FIELD_WRITES)

    @field_validator("record_id", "record_name")
    @classmethod
    def validate_exact_record_metadata(cls, value: str) -> str:
        if value.strip() != value:
            raise ValueError("record metadata cannot contain surrounding whitespace")
        return value

    @model_validator(mode="after")
    def validate_unique_fields(self) -> "CrmBatchChangeRecord":
        fields = [change.field for change in self.changes]
        if len(fields) != len(set(fields)):
            raise ValueError("record changes cannot contain duplicate field names")
        return self


class CrmBatchChangeContent(BaseModel):
    """Reviewed batch-update draft lifecycle."""

    model_config = ConfigDict(extra="forbid")

    operation: Literal["update"]
    object_type: Literal["accounts", "contacts", "opportunities"]
    records: list[CrmBatchChangeRecord] = Field(min_length=BATCH_MIN_ITEMS, max_length=BATCH_MAX_ITEMS)

    @field_validator("records", mode="before")
    @classmethod
    def decode_records_transport(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        try:
            return json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError("records must contain a valid JSON array") from exc

    @model_validator(mode="after")
    def validate_unique_records(self) -> "CrmBatchChangeContent":
        record_ids = [record.record_id for record in self.records]
        if len(record_ids) != len(set(record_ids)):
            raise ValueError("records cannot contain duplicate record IDs")
        field_write_count = sum(len(record.changes) for record in self.records)
        if field_write_count > BATCH_MAX_FIELD_WRITES:
            raise ValueError(f"batch changes cannot include more than {BATCH_MAX_FIELD_WRITES} field changes")
        return self


class CrmBatchSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    requested: int = Field(ge=BATCH_MIN_ITEMS, le=BATCH_MAX_ITEMS)
    succeeded: int = Field(ge=0, le=BATCH_MAX_ITEMS)
    with_issues: int = Field(ge=0, le=BATCH_MAX_ITEMS)
    failed: int = Field(ge=0, le=BATCH_MAX_ITEMS)
    outcome_unknown: int = Field(ge=0, le=BATCH_MAX_ITEMS)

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
    error: str | None
    name: str = Field(min_length=1)
    fields: dict[str, JsonValue]
    search_index_success: bool | None
    crm_writeback_partial: bool | None

    @field_validator("id", "error", "name")
    @classmethod
    def validate_exact_optional_strings(cls, value: str | None) -> str | None:
        if value is not None and (not value or value.strip() != value):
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
                raise ValueError("successful batch rows cannot be unknown or include an error")
        elif self.error is None:
            raise ValueError("unsuccessful batch rows require an exact error")
        elif self.outcome_unknown:
            if self.syncly_persisted is False:
                raise ValueError("unknown batch rows cannot report failed Syncly persistence")
        elif self.syncly_persisted is True:
            if not self.fields:
                raise ValueError("confirmed CRM rejections require the Syncly-confirmed field values")
        elif self.syncly_persisted is not False:
            raise ValueError("confirmed failures require an exact Syncly persistence outcome")
        return self


class CrmBatchApplyResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    operation: Literal["update"]
    object_type: Literal["accounts", "contacts", "opportunities"]
    summary: CrmBatchSummary
    results: list[CrmBatchResultRow] = Field(min_length=BATCH_MIN_ITEMS, max_length=BATCH_MAX_ITEMS)

    @model_validator(mode="after")
    def validate_rows(self) -> "CrmBatchApplyResult":
        if len(self.results) != self.summary.requested:
            raise ValueError("batch result must contain one row per requested record")
        indexes = [row.index for row in self.results]
        if indexes != list(range(self.summary.requested)):
            raise ValueError("batch result rows must remain in submitted order")
        succeeded = sum(row.ok is True for row in self.results)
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
        ):
            raise ValueError("batch summary must match the per-record results")
        return self


class CrmBatchToolResult(CrmBatchApplyResult):
    success: bool

    @model_validator(mode="after")
    def validate_success(self) -> "CrmBatchToolResult":
        if self.success != (self.summary.succeeded == self.summary.requested):
            raise ValueError("batch success must mean every record write was confirmed")
        return self


__all__ = [
    "CrmBatchApplyResult",
    "CrmBatchChangeContent",
    "CrmBatchChangeRecord",
    "CrmBatchFieldChange",
    "CrmBatchResultRow",
    "CrmBatchSummary",
    "CrmBatchToolResult",
]
