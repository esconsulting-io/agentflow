import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationInfo, field_validator, model_validator

CRM_OPTION_FIELD_TYPES = frozenset(
    {
        "array",
        "dropdown",
        "enum",
        "multi_select",
        "multi_picklist",
        "multipicklist",
        "multiselect",
        "multiselect_list",
        "picklist",
        "select",
        "single_select",
    }
)


class CrmFieldOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: str = Field(min_length=1)
    label: str | None = None
    color: str | None = None
    icon: str | None = None

    @field_validator("value")
    @classmethod
    def validate_value(cls, value: str) -> str:
        if value.strip() != value:
            raise ValueError("option value cannot contain surrounding whitespace")
        return value


class CrmFieldChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: str = Field(min_length=1)
    field_id: str | None = Field(default=None, min_length=1)
    label: str | None = None
    field_type: str = Field(min_length=1)
    options: list[CrmFieldOption] | None = None
    old_value: JsonValue
    new_value: JsonValue

    @field_validator("field", "field_type")
    @classmethod
    def validate_required_metadata(cls, value: str, info: ValidationInfo) -> str:
        if value.strip() != value:
            raise ValueError(f"{info.field_name} cannot contain surrounding whitespace")
        return value

    @field_validator("field_id", "label")
    @classmethod
    def validate_optional_metadata(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is not None and value.strip() != value:
            raise ValueError(f"{info.field_name} cannot contain surrounding whitespace")
        return value

    @model_validator(mode="after")
    def validate_options_contract(self) -> "CrmFieldChange":
        if self.field_type.lower() in CRM_OPTION_FIELD_TYPES and not self.options:
            raise ValueError(f"{self.field_type} fields require options")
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
    def parse_json_list_fields(cls, value: Any) -> Any:
        if isinstance(value, str):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return value
        return value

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


__all__ = ["CrmChangeContent", "CrmFieldChange", "CrmFieldOption"]
