"""Compatibility contract for pre-A2MDX custom artifact renderers."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
import json
import math
import re
from typing import Annotated, Literal

from babel.core import get_global
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, StrictInt, field_validator, model_validator

_FIELD_KEY_PATTERN = r"^[a-z_][a-z0-9_]*$"
_OPTION_VALUE_PATTERN = r"^[a-z0-9]+(?:_[a-z0-9]+)*$"
_ISO_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_4217_CURRENCIES = frozenset(get_global("all_currencies"))

LegacyCustomArtifactTone = Literal["neutral", "positive", "warning", "critical", "info"]
LegacyCustomArtifactDateStyle = Literal["short", "medium", "long"]
LegacyCustomArtifactDecimalPlaces = Annotated[StrictInt, Field(ge=0, le=4)]


def _reject_surrounding_whitespace(value: str) -> str:
    if value != value.strip():
        raise ValueError("must not include leading or trailing whitespace")
    return value


class LegacyCustomArtifactFieldBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=64, pattern=_FIELD_KEY_PATTERN)
    label: str = Field(min_length=1, max_length=100, pattern=r"\S")

    _clean_label = field_validator("label")(_reject_surrounding_whitespace)


class LegacyCustomArtifactTextField(LegacyCustomArtifactFieldBase):
    kind: Literal["text"]


class LegacyCustomArtifactNumberField(LegacyCustomArtifactFieldBase):
    kind: Literal["number"]
    decimal_places: LegacyCustomArtifactDecimalPlaces = 2


class LegacyCustomArtifactCurrencyField(LegacyCustomArtifactFieldBase):
    kind: Literal["currency"]
    currency: str = Field(min_length=3, max_length=3, pattern=r"^[A-Z]{3}$")
    decimal_places: LegacyCustomArtifactDecimalPlaces = 2

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, value: str) -> str:
        if value not in _ISO_4217_CURRENCIES:
            raise ValueError("must be a recognized ISO 4217 currency code")
        return value


class LegacyCustomArtifactPercentageField(LegacyCustomArtifactFieldBase):
    kind: Literal["percentage"]
    decimal_places: LegacyCustomArtifactDecimalPlaces = 0


class LegacyCustomArtifactDateField(LegacyCustomArtifactFieldBase):
    kind: Literal["date"]
    date_style: LegacyCustomArtifactDateStyle = "medium"


class LegacyCustomArtifactChoiceOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: str = Field(min_length=1, max_length=64, pattern=_OPTION_VALUE_PATTERN)
    label: str = Field(min_length=1, max_length=100, pattern=r"\S")

    _clean_label = field_validator("label")(_reject_surrounding_whitespace)


class LegacyCustomArtifactStatusOption(LegacyCustomArtifactChoiceOption):
    tone: LegacyCustomArtifactTone


class LegacyCustomArtifactStatusField(LegacyCustomArtifactFieldBase):
    kind: Literal["status"]
    options: list[LegacyCustomArtifactStatusOption] = Field(min_length=2, max_length=12)

    @model_validator(mode="after")
    def validate_unique_options(self) -> LegacyCustomArtifactStatusField:
        _validate_unique_option_values(self.options)
        return self


class LegacyCustomArtifactListField(LegacyCustomArtifactFieldBase):
    kind: Literal["list"]


class LegacyCustomArtifactSelectField(LegacyCustomArtifactFieldBase):
    kind: Literal["select"]
    options: list[LegacyCustomArtifactChoiceOption] = Field(min_length=2, max_length=20)
    helper_text: str | None = Field(default=None, min_length=1, max_length=240, pattern=r"\S")
    required: StrictBool = True

    @field_validator("helper_text")
    @classmethod
    def reject_helper_whitespace(cls, value: str | None) -> str | None:
        return _reject_surrounding_whitespace(value) if value is not None else None

    @model_validator(mode="after")
    def validate_unique_options(self) -> LegacyCustomArtifactSelectField:
        _validate_unique_option_values(self.options)
        return self


LegacyCustomArtifactField = Annotated[
    LegacyCustomArtifactTextField
    | LegacyCustomArtifactNumberField
    | LegacyCustomArtifactCurrencyField
    | LegacyCustomArtifactPercentageField
    | LegacyCustomArtifactDateField
    | LegacyCustomArtifactStatusField
    | LegacyCustomArtifactListField
    | LegacyCustomArtifactSelectField,
    Field(discriminator="kind"),
]


def _validate_unique_option_values(options: Sequence[LegacyCustomArtifactChoiceOption]) -> None:
    values = [option.value for option in options]
    if len(values) != len(set(values)):
        raise ValueError("option values must be unique")


class LegacyCustomArtifactSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=64, pattern=_FIELD_KEY_PATTERN)
    title: str = Field(min_length=1, max_length=100, pattern=r"\S")
    description: str | None = Field(default=None, min_length=1, max_length=240, pattern=r"\S")
    fields: list[LegacyCustomArtifactField] = Field(min_length=1, max_length=12)

    @field_validator("title")
    @classmethod
    def reject_title_whitespace(cls, value: str) -> str:
        return _reject_surrounding_whitespace(value)

    @field_validator("description")
    @classmethod
    def reject_description_whitespace(cls, value: str | None) -> str | None:
        return _reject_surrounding_whitespace(value) if value is not None else None


class LegacyCustomArtifactRenderSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1]
    sections: list[LegacyCustomArtifactSection] = Field(min_length=1, max_length=6)

    @property
    def fields(self) -> list[LegacyCustomArtifactField]:
        return [field for section in self.sections for field in section.fields]

    @model_validator(mode="after")
    def validate_unique_keys_and_field_limit(self) -> LegacyCustomArtifactRenderSpec:
        section_keys = [section.key for section in self.sections]
        if len(section_keys) != len(set(section_keys)):
            raise ValueError("render_spec section keys must be unique")
        if len(self.fields) > 12:
            raise ValueError("render_spec cannot contain more than 12 fields")
        field_keys = [field.key for field in self.fields]
        if len(field_keys) != len(set(field_keys)):
            raise ValueError("render_spec field keys must be unique")
        return self


class LegacyCustomArtifactDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    render_spec: LegacyCustomArtifactRenderSpec
    example_content: dict[str, JsonValue]

    @model_validator(mode="after")
    def validate_example(self) -> LegacyCustomArtifactDefinition:
        validate_legacy_custom_artifact_content(self.render_spec, self.example_content)
        return self


def _require_finite_number(field: LegacyCustomArtifactField, value: JsonValue) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"artifact content field '{field.key}' must be a finite number")
    return float(value)


def _validate_choice_value(
    field: LegacyCustomArtifactStatusField | LegacyCustomArtifactSelectField,
    value: JsonValue,
) -> None:
    if value is None and isinstance(field, LegacyCustomArtifactSelectField) and not field.required:
        return
    allowed = {option.value for option in field.options}
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"artifact content field '{field.key}' must be a declared option value")


def validate_legacy_custom_artifact_content(
    render_spec: LegacyCustomArtifactRenderSpec | dict,
    content: dict[str, JsonValue],
) -> None:
    """Validate runtime content against the preserved semantic render spec."""
    spec = (
        render_spec
        if isinstance(render_spec, LegacyCustomArtifactRenderSpec)
        else LegacyCustomArtifactRenderSpec.model_validate(render_spec)
    )
    expected = {field.key for field in spec.fields}
    actual = set(content)
    missing = sorted(expected - actual)
    unknown = sorted(actual - expected)
    if missing or unknown:
        details = []
        if missing:
            details.append(f"missing: {', '.join(missing)}")
        if unknown:
            details.append(f"unknown: {', '.join(unknown)}")
        raise ValueError(f"artifact content keys must exactly match render_spec ({'; '.join(details)})")

    for field in spec.fields:
        value = content[field.key]
        if isinstance(field, LegacyCustomArtifactListField):
            if not isinstance(value, list) or not value:
                raise ValueError(f"artifact content field '{field.key}' must be a non-empty list of strings")
            if any(not isinstance(item, str) or not item.strip() for item in value):
                raise ValueError(f"artifact content field '{field.key}' must contain only non-empty strings")
        elif isinstance(field, (LegacyCustomArtifactNumberField, LegacyCustomArtifactCurrencyField)):
            _require_finite_number(field, value)
        elif isinstance(field, LegacyCustomArtifactPercentageField):
            number = _require_finite_number(field, value)
            if number < 0 or number > 100:
                raise ValueError(f"artifact content field '{field.key}' must be between 0 and 100")
        elif isinstance(field, LegacyCustomArtifactDateField):
            if not isinstance(value, str) or not _ISO_DATE_PATTERN.fullmatch(value):
                raise ValueError(f"artifact content field '{field.key}' must use YYYY-MM-DD")
            try:
                date.fromisoformat(value)
            except ValueError as exc:
                raise ValueError(f"artifact content field '{field.key}' must use a valid YYYY-MM-DD date") from exc
        elif isinstance(field, (LegacyCustomArtifactStatusField, LegacyCustomArtifactSelectField)):
            _validate_choice_value(field, value)
        elif not isinstance(value, str) or not value.strip():
            raise ValueError(f"artifact content field '{field.key}' must be a non-empty string")


def _teaching_type(field: LegacyCustomArtifactField) -> str:
    if isinstance(field, LegacyCustomArtifactListField):
        return "array of strings"
    if isinstance(field, LegacyCustomArtifactCurrencyField):
        return f"number rendered as {field.currency} currency"
    if isinstance(field, LegacyCustomArtifactPercentageField):
        return "number from 0 through 100, rendered as a percentage"
    if isinstance(field, LegacyCustomArtifactNumberField):
        return "number"
    if isinstance(field, LegacyCustomArtifactDateField):
        return "string in YYYY-MM-DD format"
    if isinstance(field, (LegacyCustomArtifactStatusField, LegacyCustomArtifactSelectField)):
        nullable = " or null" if isinstance(field, LegacyCustomArtifactSelectField) and not field.required else ""
        values = ", ".join(f"`{option.value}`" for option in field.options)
        return f"string{nullable}; one of {values}"
    return "string"


def build_legacy_custom_artifact_teaching_prompt(
    *,
    name: str,
    label: str,
    description: str,
    render_spec: LegacyCustomArtifactRenderSpec,
    example_content: dict[str, JsonValue],
) -> str:
    """Rebuild the original prompt for a preserved legacy renderer."""
    field_lines = []
    for section in render_spec.sections:
        field_lines.append(f"## {section.title}")
        for field in section.fields:
            field_lines.append(f"- `{field.key}` ({_teaching_type(field)}): {field.label}")

    example_json = json.dumps(example_content, indent=2, ensure_ascii=False)
    fields = "\n".join(field_lines)
    return f"""# {label}

{description}

Use this artifact when the user needs the finished result described above. Emit exactly one `<{name}>` artifact
whose body is a JSON object with exactly these fields:

{fields}

Example:

```xml
<{name}>
{example_json}
</{name}>
```

Do not add, omit, rename, or change the type of any field. Use only information supported by the conversation and
available context. Use null only for a select field explicitly declared optional. If any other required value is
unavailable, do not emit the artifact; explain what is missing instead of inventing a value.
"""


__all__ = [
    "LegacyCustomArtifactDefinition",
    "LegacyCustomArtifactRenderSpec",
    "build_legacy_custom_artifact_teaching_prompt",
    "validate_legacy_custom_artifact_content",
]
