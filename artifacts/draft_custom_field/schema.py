import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class DraftCustomFieldContent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    object_type: Literal["accounts", "contacts", "opportunities"]
    label: str = Field(min_length=1)
    field_type: Literal["text", "number", "boolean", "date", "picklist", "multi_picklist"]
    field_kind: Literal["custom"] = "custom"
    description: str | None = None
    options: list[str] = Field(default_factory=list)

    @field_validator("options", mode="before")
    @classmethod
    def parse_json_options(cls, value: Any) -> Any:
        if isinstance(value, str):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return value
        return value

    @field_validator("label", "description")
    @classmethod
    def validate_exact_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value != value.strip():
            raise ValueError("value cannot contain surrounding whitespace")
        return value

    @field_validator("options")
    @classmethod
    def validate_exact_unique_options(cls, value: list[str]) -> list[str]:
        for option in value:
            if not option or option != option.strip():
                raise ValueError("options must contain non-empty exact strings")
        if len(value) != len(set(value)):
            raise ValueError("options cannot contain duplicates")
        return value

    @model_validator(mode="after")
    def validate_options_for_field_type(self) -> "DraftCustomFieldContent":
        if self.field_type in {"picklist", "multi_picklist"} and not self.options:
            raise ValueError("picklist and multi_picklist fields require options")
        if self.field_type not in {"picklist", "multi_picklist"} and self.options:
            raise ValueError("options are only allowed for picklist and multi_picklist fields")
        return self


__all__ = ["DraftCustomFieldContent"]
