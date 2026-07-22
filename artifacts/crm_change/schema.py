from datetime import date, datetime
import json
import math
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationInfo, field_validator, model_validator

CRM_OPTION_FIELD_TYPES = frozenset(
    {
        "array",
        "multiselect",
        "picklist",
    }
)
CRM_FIELD_TYPES = frozenset(
    {
        "array",
        "boolean",
        "currency",
        "date",
        "datetime",
        "integer",
        "multiselect",
        "number",
        "picklist",
        "string",
        "text",
    }
)


class CrmFieldOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: str = Field(min_length=1)
    label: str = Field(min_length=1)
    color: str | None = None
    icon: str | None = None

    @field_validator("value", "label")
    @classmethod
    def validate_required_metadata(cls, value: str, info: ValidationInfo) -> str:
        if value.strip() != value:
            raise ValueError(f"option {info.field_name} cannot contain surrounding whitespace")
        return value

    @field_validator("color", "icon")
    @classmethod
    def validate_optional_metadata(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is not None and (not value or value.strip() != value):
            raise ValueError(f"option {info.field_name} must be null or a non-empty exact string")
        return value


class CrmFieldChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: str = Field(min_length=1)
    field_id: str | None = Field(default=None, min_length=1)
    label: str = Field(min_length=1)
    field_type: str = Field(min_length=1)
    options: list[CrmFieldOption] | None = None
    old_value: JsonValue
    new_value: JsonValue

    @field_validator("field", "label", "field_type")
    @classmethod
    def validate_required_metadata(cls, value: str, info: ValidationInfo) -> str:
        if value.strip() != value:
            raise ValueError(f"{info.field_name} cannot contain surrounding whitespace")
        return value

    @field_validator("field_id")
    @classmethod
    def validate_optional_metadata(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is not None and value.strip() != value:
            raise ValueError(f"{info.field_name} cannot contain surrounding whitespace")
        return value

    @model_validator(mode="after")
    def validate_options_contract(self) -> "CrmFieldChange":
        if self.field_type not in CRM_FIELD_TYPES:
            raise ValueError(f"Unsupported exact field_type: {self.field_type}")
        if self.field_type in CRM_OPTION_FIELD_TYPES and not self.options:
            raise ValueError(f"{self.field_type} fields require options")
        if self.field_type not in CRM_OPTION_FIELD_TYPES and self.options is not None:
            raise ValueError(f"{self.field_type} fields cannot include options")
        if self.options is not None:
            values = [option.value for option in self.options]
            if len(values) != len(set(values)):
                raise ValueError("field options cannot contain duplicate values")
        value = self.new_value
        if value is None:
            return self

        option_values = [] if self.options is None else [option.value for option in self.options]
        if self.field_type == "multiselect":
            if not isinstance(value, list):
                raise ValueError("multiselect new_value must be a native JSON array")
            if any(not isinstance(item, str) or not item or item.strip() != item for item in value):
                raise ValueError("multiselect new_value items must be non-empty exact strings")
            if len(value) != len(set(value)):
                raise ValueError("multiselect new_value cannot contain duplicates")
            if any(item not in option_values for item in value):
                raise ValueError("multiselect new_value must use exact option values")
            return self

        if self.field_type in {"array", "picklist"}:
            if not isinstance(value, str) or not value or value.strip() != value:
                raise ValueError(f"{self.field_type} new_value must be a non-empty exact string")
            if value not in option_values:
                raise ValueError(f"{self.field_type} new_value must use an exact option value")
            return self

        if self.field_type == "boolean":
            if type(value) is not bool:
                raise ValueError("boolean new_value must be a native JSON boolean")
            return self

        if self.field_type in {"currency", "integer", "number"}:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{self.field_type} new_value must be a finite native JSON number")
            if self.field_type == "integer" and not float(value).is_integer():
                raise ValueError("integer new_value must be an integer")
            return self

        if not isinstance(value, str) or not value or value.strip() != value:
            raise ValueError(f"{self.field_type} new_value must be a non-empty exact string or null")
        try:
            if self.field_type == "date":
                date.fromisoformat(value)
            elif self.field_type == "datetime":
                datetime.fromisoformat(f"{value[:-1]}+00:00" if value.endswith("Z") else value)
        except ValueError as exc:
            expected = "YYYY-MM-DD" if self.field_type == "date" else "an ISO datetime"
            raise ValueError(f"{self.field_type} new_value must be {expected}") from exc
        return self


class CrmChangeContent(BaseModel):
    """Reviewed CRM draft lifecycle."""

    model_config = ConfigDict(extra="forbid")

    operation: Literal["create", "update", "delete"]
    object_type: Literal["accounts", "contacts", "opportunities"]
    record_id: str | None = None
    record_name: str = Field(min_length=1)
    changes: list[CrmFieldChange] = Field(default_factory=list)

    @field_validator("changes", mode="before")
    @classmethod
    def decode_changes_transport(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        try:
            return json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError("changes must contain a valid JSON array") from exc

    @field_validator("record_id")
    @classmethod
    def validate_record_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value.strip() != value:
            raise ValueError("record_id cannot contain surrounding whitespace")
        return value

    @field_validator("record_name")
    @classmethod
    def validate_record_name(cls, value: str) -> str:
        if value.strip() != value:
            raise ValueError("record_name cannot contain surrounding whitespace")
        return value

    @model_validator(mode="after")
    def validate_operation_contract(self) -> "CrmChangeContent":
        if self.operation == "create" and self.record_id is not None:
            raise ValueError("record_id must be omitted for create")
        if self.operation in {"update", "delete"} and not self.record_id:
            raise ValueError("record_id is required for update and delete")
        if self.operation in {"create", "update"} and not self.changes:
            raise ValueError("changes are required for create and update")
        if self.operation == "create" and any(change.old_value is not None for change in self.changes):
            raise ValueError("create changes must use null old_value")
        if self.operation == "delete" and self.changes:
            raise ValueError("changes must be empty for delete")
        fields = [change.field for change in self.changes]
        if len(fields) != len(set(fields)):
            raise ValueError("changes cannot contain duplicate field names")
        return self


__all__ = ["CRM_FIELD_TYPES", "CRM_OPTION_FIELD_TYPES", "CrmChangeContent", "CrmFieldChange", "CrmFieldOption"]
