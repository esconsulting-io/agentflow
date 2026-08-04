from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from artifacts.crm_change.schema import CrmFieldChange
from framework.exceptions import ToolError
from tools._record_metadata import load_record_metadata
from tools.records.batch_contract import BATCH_MAX_FIELD_WRITES, BATCH_MAX_ITEMS, BATCH_MIN_ITEMS
from tools.records.field_mapping import RecordObjectType, _validate_object_type
from tools.records.value_coercion import _build_mapping_field_reference, _coerce_update_value


class BatchRecordUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    record_id: str = Field(min_length=1, description="Record ID from search_records, list_records, or get_record.")
    record_name: str = Field(
        min_length=1,
        description="Exact reviewed record name carried into the batch result.",
    )
    fields: Annotated[
        dict[str, Any],
        Field(
            min_length=1,
            description="Canonical field names and exact reviewed values.",
        ),
    ]
    field_ids: dict[str, str] = Field(
        min_length=1,
        description="Reviewed canonical field-name to mapping-ID pairs from get_record_fields.",
    )
    field_types: dict[str, str] = Field(
        min_length=1,
        description="Reviewed canonical field-name to exact field-type pairs from get_record_fields.",
    )

    @field_validator("record_id", "record_name")
    @classmethod
    def validate_exact_metadata(cls, value: str) -> str:
        if value.strip() != value:
            raise ValueError("batch update metadata must not contain surrounding whitespace")
        return value

    @field_validator("field_ids", "field_types")
    @classmethod
    def validate_exact_field_contract(cls, value: dict[str, str]) -> dict[str, str]:
        if any(not field_name or field_name.strip() != field_name for field_name in value):
            raise ValueError("field contract keys must be non-empty exact strings")
        if any(not field_value or field_value.strip() != field_value for field_value in value.values()):
            raise ValueError("field contract values must be non-empty exact strings")
        return value

    @model_validator(mode="after")
    def validate_field_contract_matches_fields(self) -> BatchRecordUpdate:
        if set(self.field_ids) != set(self.fields) or set(self.field_types) != set(self.fields):
            raise ValueError("field_ids and field_types must exactly match fields")
        return self


@dataclass(frozen=True, slots=True)
class PreparedBatchRecordUpdate:
    index: int
    record_id: str
    record_name: str
    reviewed_fields: dict[str, Any]
    write_fields: dict[str, Any]
    field_ids: dict[str, str]


def require_batch_items_count(items: Sequence[Any], *, field_name: str, tool_name: str) -> None:
    if not isinstance(items, list) or len(items) < BATCH_MIN_ITEMS:
        raise ToolError(
            f"{field_name} must include at least two items",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    if len(items) > BATCH_MAX_ITEMS:
        raise ToolError(
            f"{field_name} cannot include more than {BATCH_MAX_ITEMS} items",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )


def _batch_mapping_contracts_by_id(
    field_mappings: list[dict[str, Any]],
    *,
    tool_name: str,
) -> dict[str, dict[str, Any]]:
    mapped_fields_by_id: dict[str, dict[str, Any]] = {}
    for index, mapping in enumerate(field_mappings):
        if not isinstance(mapping, dict):
            raise ToolError(
                f"get_record_fields returned a malformed mapping at index {index}",
                tool_name=tool_name,
                error_type="INVALID_RESULT",
            )
        field_reference = _build_mapping_field_reference(mapping)
        field_id = field_reference["field_uuid"]
        if field_id in mapped_fields_by_id:
            raise ToolError(
                f"get_record_fields returned duplicate mapping ID `{field_id}`",
                tool_name=tool_name,
                error_type="INVALID_RESULT",
            )
        mapped_fields_by_id[field_id] = field_reference
    return mapped_fields_by_id


def _encode_reviewed_field_value(
    *,
    field_name: str,
    value: Any,
    field_reference: dict[str, Any],
    reviewed_field_id: str,
    reviewed_field_type: str,
    tool_name: str,
) -> str | None:
    try:
        change = CrmFieldChange.model_validate(
            {
                "field": field_name,
                "field_id": reviewed_field_id,
                "label": field_reference["label"],
                "field_type": reviewed_field_type,
                "options": field_reference.get("field_options"),
                "old_value": None,
                "new_value": value,
            }
        )
    except ValidationError as exc:
        raise ToolError(
            exc.errors()[0]["msg"],
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        ) from exc
    return _coerce_update_value(change.new_value, field_reference, tool_name=tool_name)


async def prepare_batch_record_updates(
    object_type: RecordObjectType,
    updates: Sequence[BatchRecordUpdate | dict[str, Any]],
) -> tuple[RecordObjectType, list[PreparedBatchRecordUpdate]]:
    """Validate an exact reviewed batch before any record mutation begins."""
    tool_name = "batch_update_records"
    object_type = _validate_object_type(object_type, tool_name=tool_name)
    require_batch_items_count(updates, field_name="updates", tool_name=tool_name)

    parsed_updates: list[BatchRecordUpdate] = []
    input_errors: list[str] = []
    for index, update in enumerate(updates):
        try:
            parsed_updates.append(
                update if isinstance(update, BatchRecordUpdate) else BatchRecordUpdate.model_validate(update)
            )
        except ValidationError as exc:
            input_errors.append(f"updates[{index}]: {exc.errors()[0]['msg']}")
    if input_errors:
        raise ToolError(
            "; ".join(input_errors),
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    field_write_count = sum(len(update.fields) for update in parsed_updates)
    if field_write_count > BATCH_MAX_FIELD_WRITES:
        raise ToolError(
            f"updates cannot include more than {BATCH_MAX_FIELD_WRITES} total field writes",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    try:
        field_mappings, _ = await load_record_metadata(object_type, tool_name=tool_name)
        mapped_fields_by_id = _batch_mapping_contracts_by_id(field_mappings, tool_name=tool_name)
    except ToolError as exc:
        if exc.error_type != "INVALID_RESULT":
            raise
        raise ToolError(
            exc.message,
            tool_name=tool_name,
            is_retryable=False,
            error_type="PRE_MUTATION_INVALID_RESULT",
        ) from exc
    prepared_updates: list[PreparedBatchRecordUpdate] = []
    field_errors: list[str] = []
    for index, update in enumerate(parsed_updates):
        try:
            missing_field_mappings = [
                field_name
                for field_name, reviewed_field_id in update.field_ids.items()
                if reviewed_field_id not in mapped_fields_by_id
            ]
            if missing_field_mappings:
                formatted_fields = ", ".join(f"`{field_name}`" for field_name in missing_field_mappings)
                raise ToolError(
                    f"{formatted_fields} cannot confirm connected CRM writeback because no field mapping is available",
                    tool_name=tool_name,
                    is_retryable=False,
                    error_type="VALIDATION_ERROR",
                )
            renamed_fields = [
                field_name
                for field_name, reviewed_field_id in update.field_ids.items()
                if mapped_fields_by_id[reviewed_field_id]["name"] != field_name
            ]
            if renamed_fields:
                formatted_fields = ", ".join(f"`{field_name}`" for field_name in renamed_fields)
                raise ToolError(
                    f"The field mapping changed after review for {formatted_fields}",
                    tool_name=tool_name,
                    is_retryable=False,
                    error_type="VALIDATION_ERROR",
                )
            changed_field_types = [
                field_name
                for field_name, reviewed_field_type in update.field_types.items()
                if mapped_fields_by_id[update.field_ids[field_name]]["type"] != reviewed_field_type
            ]
            if changed_field_types:
                formatted_fields = ", ".join(f"`{field_name}`" for field_name in changed_field_types)
                raise ToolError(
                    f"The field type changed after review for {formatted_fields}",
                    tool_name=tool_name,
                    is_retryable=False,
                    error_type="VALIDATION_ERROR",
                )
            write_fields = {
                field_name: _encode_reviewed_field_value(
                    field_name=field_name,
                    value=value,
                    field_reference=mapped_fields_by_id[update.field_ids[field_name]],
                    reviewed_field_id=update.field_ids[field_name],
                    reviewed_field_type=update.field_types[field_name],
                    tool_name=tool_name,
                )
                for field_name, value in update.fields.items()
            }
            prepared_updates.append(
                PreparedBatchRecordUpdate(
                    index=index,
                    record_id=update.record_id,
                    record_name=update.record_name,
                    reviewed_fields=dict(update.fields),
                    write_fields=write_fields,
                    field_ids=update.field_ids,
                )
            )
        except ToolError as exc:
            if exc.error_type != "VALIDATION_ERROR":
                raise
            field_errors.append(f"updates[{index}]: {exc.message}")
    if field_errors:
        raise ToolError(
            "; ".join(field_errors),
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    return object_type, prepared_updates


__all__ = [
    "BatchRecordUpdate",
    "PreparedBatchRecordUpdate",
    "prepare_batch_record_updates",
    "require_batch_items_count",
]
