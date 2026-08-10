from __future__ import annotations

from datetime import datetime
import re
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

MENTION_KEY_PATTERN = r"^[a-z0-9_]+$"
MentionTrigger = Literal["@", "#", "/"]
DEFAULT_MENTION_TRIGGER: MentionTrigger = "@"
_KEY_RE = re.compile(MENTION_KEY_PATTERN)
_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_CLASS_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_SQL_SAFE_FIELD_ID_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _validate_mention_key(value: str) -> str:
    if value != value.strip():
        raise ValueError("cannot include leading or trailing whitespace")
    if not _KEY_RE.fullmatch(value):
        raise ValueError(f"must match {MENTION_KEY_PATTERN}")
    return value


def _validate_mention_trigger(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    if value != value.strip():
        raise ValueError("trigger cannot include leading or trailing whitespace")
    if any(ch.isspace() for ch in value):
        raise ValueError("trigger cannot contain whitespace")
    return value


class MentionTriggerOption(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    value: MentionTrigger
    label: str = Field(min_length=1, max_length=80)
    description: str = Field(min_length=1, max_length=255)


MENTION_TRIGGER_OPTIONS: tuple[MentionTriggerOption, ...] = (
    MentionTriggerOption(value="@", label="At mention", description="Mention records and people with @."),
    MentionTriggerOption(value="#", label="Hash mention", description="Mention channels and grouped records with #."),
    MentionTriggerOption(value="/", label="Slash mention", description="Mention files and knowledge sources with /."),
)


class MentionDisplayConfig(BaseModel):
    """Stable UI contract for rendering a mention type in pickers and badges."""

    model_config = ConfigDict(extra="forbid")

    section_label: str | None = Field(default=None, min_length=1, max_length=80)
    badge_style: str = Field(default="default", min_length=1, max_length=64)
    badge_class: str | None = Field(default=None, min_length=1, max_length=120)
    option_class: str | None = Field(default=None, min_length=1, max_length=120)

    @field_validator("badge_style")
    @classmethod
    def _validate_badge_style(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("badge_style cannot include leading or trailing whitespace")
        if not _TOKEN_RE.fullmatch(value):
            raise ValueError("badge_style must be a lowercase token")
        return value

    @field_validator("section_label")
    @classmethod
    def _strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value != value.strip():
            raise ValueError("must not include leading or trailing whitespace")
        if not value:
            raise ValueError("must not be blank")
        return value

    @field_validator("badge_class", "option_class")
    @classmethod
    def _validate_optional_class_token(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value != value.strip():
            raise ValueError("must not include leading or trailing whitespace")
        if not _CLASS_TOKEN_RE.fullmatch(value):
            raise ValueError("must be a single CSS class token")
        return value


class MentionDrawerConfig(BaseModel):
    """Stable click behavior contract for a mention badge."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["record", "url_template", "metadata_panel", "none"] = "none"
    record_type: str | None = Field(default=None, min_length=1, max_length=64)
    panel: str | None = Field(default=None, min_length=1, max_length=64)
    url_template: str | None = Field(default=None, min_length=1, max_length=2048)
    auto_preview: bool | None = None
    history_limit: int | None = Field(default=None, ge=1, le=100)

    @field_validator("record_type", "panel")
    @classmethod
    def _validate_optional_token(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value != value.strip():
            raise ValueError("cannot include leading or trailing whitespace")
        if not _TOKEN_RE.fullmatch(value):
            raise ValueError("must be a lowercase token")
        return value

    @field_validator("url_template")
    @classmethod
    def _validate_url_template(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value != value.strip():
            raise ValueError("url_template cannot include leading or trailing whitespace")
        if any(ch.isspace() for ch in value):
            raise ValueError("url_template cannot include whitespace")
        parsed = urlsplit(value)
        if value.startswith("/"):
            if value.startswith("//"):
                raise ValueError("url_template must be root-relative or use http(s)")
        elif parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("url_template must be root-relative or use http(s)")
        return value

    @model_validator(mode="after")
    def _validate_kind_contract(self) -> MentionDrawerConfig:
        if self.kind == "record":
            if self.record_type is None:
                raise ValueError("record drawer_config requires record_type")
            if self.panel is not None or self.url_template is not None:
                raise ValueError("record drawer_config only accepts record_type")
        elif self.kind == "url_template":
            if self.url_template is None:
                raise ValueError("url_template drawer_config requires url_template")
            if self.record_type is not None or self.panel is not None or self.history_limit is not None:
                raise ValueError("url_template drawer_config only accepts url_template and auto_preview")
        elif self.kind == "metadata_panel":
            if self.panel is None:
                raise ValueError("metadata_panel drawer_config requires panel")
            if self.record_type is not None or self.url_template is not None:
                raise ValueError("metadata_panel drawer_config only accepts panel, auto_preview, and history_limit")
        elif (
            any(value is not None for value in (self.record_type, self.panel, self.url_template, self.auto_preview))
            or self.history_limit is not None
        ):
            raise ValueError("none drawer_config cannot include behavior fields")
        return self


class MentionHoverConfig(BaseModel):
    """Stable hover behavior contract for a mention badge."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["none", "citation_preview", "metadata_panel"] = "none"
    panel: str | None = Field(default=None, min_length=1, max_length=64)
    preload: bool = False

    @field_validator("panel")
    @classmethod
    def _validate_panel_token(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value != value.strip():
            raise ValueError("panel cannot include leading or trailing whitespace")
        if not _TOKEN_RE.fullmatch(value):
            raise ValueError("panel must be a lowercase token")
        return value

    @model_validator(mode="after")
    def _validate_kind_contract(self) -> MentionHoverConfig:
        if self.kind == "metadata_panel":
            if self.panel is None:
                raise ValueError("metadata_panel hover_config requires panel")
        elif self.panel is not None:
            raise ValueError(f"{self.kind} hover_config cannot include panel")
        if self.kind == "none" and self.preload:
            raise ValueError("none hover_config cannot preload")
        return self


class MentionSearchContext(BaseModel):
    """Request context passed to provider adapters."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    current_user: Any | None = None
    agent_id: str | None = None


class MentionDefinition(BaseModel):
    """Tenant-facing mention type definition.

    ``provider_key`` selects a developer-authored adapter. Tenant admins can
    configure fields, display, drawer, and enrichment behavior for providers
    that opt in to tenant configuration, but they do not author arbitrary SQL,
    GraphQL, HTTP, or Python.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    key: str = Field(min_length=1, max_length=64, pattern=MENTION_KEY_PATTERN)
    label: str = Field(min_length=1, max_length=255)
    description: str = Field(default="", max_length=1024)
    trigger: MentionTrigger = DEFAULT_MENTION_TRIGGER
    icon: str = Field(default="keyword-tag", max_length=100)
    icon_color: str = Field(default="gray", max_length=64)
    provider_key: str = Field(min_length=1, max_length=64, pattern=MENTION_KEY_PATTERN)
    source_config: dict[str, Any] = Field(default_factory=dict)
    display_config: dict[str, Any] = Field(default_factory=dict)
    drawer_config: dict[str, Any] = Field(default_factory=dict)
    hover_config: dict[str, Any] = Field(default_factory=dict)
    enrichment_config: dict[str, Any] = Field(default_factory=dict)
    ref_config: dict[str, str] = Field(default_factory=dict)
    is_system: bool = False
    is_enabled: bool = True
    created_by_user_id: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @field_validator("key", "provider_key")
    @classmethod
    def _validate_key(cls, value: str) -> str:
        return _validate_mention_key(value)

    @field_validator("trigger", mode="before")
    @classmethod
    def _validate_trigger(cls, value: str) -> str:
        return _validate_mention_trigger(value)

    @field_validator("display_config")
    @classmethod
    def _validate_display_config(cls, value: dict[str, Any]) -> dict[str, Any]:
        return MentionDisplayConfig(**value).model_dump(mode="python", exclude_none=True)

    @field_validator("drawer_config")
    @classmethod
    def _validate_drawer_config(cls, value: dict[str, Any]) -> dict[str, Any]:
        return MentionDrawerConfig(**value).model_dump(mode="python", exclude_none=True)

    @field_validator("hover_config")
    @classmethod
    def _validate_hover_config(cls, value: dict[str, Any]) -> dict[str, Any]:
        return MentionHoverConfig(**value).model_dump(mode="python", exclude_none=True)


DataObjectMentionFilterOperator = Literal[
    "equals",
    "not_equals",
    "contains",
    "not_contains",
    "starts_with",
    "ends_with",
    "gt",
    "gte",
    "lt",
    "lte",
    "between",
    "is_empty",
    "is_not_empty",
    "is_true",
    "is_false",
]


class DataObjectMentionFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: str = Field(min_length=1, max_length=255, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    operator: DataObjectMentionFilterOperator
    value: JsonValue | None = None
    value2: JsonValue | None = None

    @model_validator(mode="after")
    def _validate_value_contract(self) -> DataObjectMentionFilter:
        no_value_operators = {"is_empty", "is_not_empty", "is_true", "is_false"}
        has_value = "value" in self.model_fields_set
        has_value2 = "value2" in self.model_fields_set
        if self.operator in no_value_operators:
            if has_value or has_value2:
                raise ValueError(f"{self.operator} does not accept value or value2")
            return self
        if not has_value or self.value is None:
            raise ValueError(f"{self.operator} requires value")
        if self.operator == "between":
            if not has_value2 or self.value2 is None:
                raise ValueError("between requires value2")
        elif has_value2:
            raise ValueError(f"{self.operator} does not accept value2")
        return self


class DataObjectMentionFilterGroup(BaseModel):
    model_config = ConfigDict(extra="forbid")

    join: Literal["and", "or"] = "and"
    filters: list[DataObjectMentionFilter] = Field(min_length=1, max_length=20)


class DataObjectMentionConfig(BaseModel):
    """Saved mapping from one mention type to an integration data object."""

    model_config = ConfigDict(extra="forbid")

    schema_slug: str = Field(min_length=1, max_length=255, pattern=r"^[A-Za-z_][A-Za-z0-9_-]*$")
    label_field: str = Field(min_length=1, max_length=255, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    subtitle_fields: list[str] = Field(default_factory=list, max_length=3)
    hover_fields: list[str] = Field(default_factory=list, max_length=6)
    search_fields: list[str] = Field(min_length=1, max_length=5)
    context_fields: list[str] = Field(min_length=1, max_length=20)
    filters: DataObjectMentionFilterGroup | None = None

    @field_validator("schema_slug", "label_field")
    @classmethod
    def _validate_exact_identifier(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("must not include leading or trailing whitespace")
        return value

    @field_validator("subtitle_fields", "hover_fields", "search_fields", "context_fields")
    @classmethod
    def _validate_field_ids(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("cannot contain duplicate field ids")
        field_pattern = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
        for value in values:
            if value != value.strip() or not field_pattern.fullmatch(value):
                raise ValueError("field ids must be exact SQL-safe identifiers")
        return values

    @model_validator(mode="after")
    def _validate_selected_field_limit(self) -> DataObjectMentionConfig:
        selected_fields = {
            self.label_field,
            *self.subtitle_fields,
            *self.hover_fields,
            *self.search_fields,
            *self.context_fields,
        }
        if len(selected_fields) > 20:
            raise ValueError("cannot select more than 20 unique fields across the mention configuration")
        return self


class MentionDataObjectField(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=255)
    label: str = Field(min_length=1, max_length=255)
    data_type: Literal["string", "number", "boolean", "date", "datetime", "json", "unknown"]
    searchable: bool
    filterable: bool
    is_primary_key: bool
    mention_supported: bool
    mention_unsupported_reason_code: str | None = Field(
        default=None, min_length=1, max_length=100, pattern=r"^[a-z0-9_]+$"
    )
    mention_unsupported_reason: str | None = Field(default=None, min_length=1, max_length=512)

    @field_validator("id")
    @classmethod
    def _validate_exact_id(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("field id must not include leading or trailing whitespace")
        return value

    @model_validator(mode="after")
    def _validate_support_contract(self) -> MentionDataObjectField:
        if self.mention_supported:
            if not _SQL_SAFE_FIELD_ID_RE.fullmatch(self.id):
                raise ValueError("supported field ids must be exact SQL-safe identifiers")
            if self.mention_unsupported_reason_code is not None or self.mention_unsupported_reason is not None:
                raise ValueError("supported fields cannot include an unsupported reason")
        elif self.mention_unsupported_reason_code is None or self.mention_unsupported_reason is None:
            raise ValueError("unsupported fields require a reason code and message")
        return self


class MentionDataObjectWarning(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str = Field(min_length=1, max_length=100, pattern=r"^[a-z0-9_]+$")
    message: str = Field(min_length=1, max_length=512)
    field_id: str | None = Field(default=None, min_length=1, max_length=255)
    discarded_physical_columns: list[str] = Field(default_factory=list)


class MentionDataObject(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    slug: str = Field(min_length=1, max_length=255, pattern=r"^[A-Za-z_][A-Za-z0-9_-]*$")
    name: str = Field(min_length=1, max_length=255)
    object_type: Literal["managed", "hotglue", "zero_copy"]
    mention_supported: bool
    mention_unsupported_reason_code: str | None = Field(
        default=None, min_length=1, max_length=100, pattern=r"^[a-z0-9_]+$"
    )
    mention_unsupported_reason: str | None = Field(default=None, min_length=1, max_length=512)
    primary_key_fields: list[str] = Field(default_factory=list)
    fields: list[MentionDataObjectField] = Field(default_factory=list)
    warnings: list[MentionDataObjectWarning] = Field(default_factory=list)

    @field_validator("primary_key_fields")
    @classmethod
    def _validate_primary_key_fields(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("primary_key_fields cannot contain duplicate field ids")
        if any(value != value.strip() or not _SQL_SAFE_FIELD_ID_RE.fullmatch(value) for value in values):
            raise ValueError("primary_key_fields must contain exact SQL-safe identifiers")
        return values

    @model_validator(mode="after")
    def _validate_catalog_contract(self) -> MentionDataObject:
        if self.mention_supported:
            if self.mention_unsupported_reason_code is not None or self.mention_unsupported_reason is not None:
                raise ValueError("supported data objects cannot include an unsupported reason")
            if not self.primary_key_fields:
                raise ValueError("supported data objects require primary_key_fields")
            if not self.fields:
                raise ValueError("supported data objects require at least one field")
        elif self.mention_unsupported_reason_code is None or self.mention_unsupported_reason is None:
            raise ValueError("unsupported data objects require a reason code and message")

        fields_by_id = {field.id: field for field in self.fields}
        missing_primary_fields = [field_id for field_id in self.primary_key_fields if field_id not in fields_by_id]
        if missing_primary_fields:
            raise ValueError(f"primary_key_fields reference missing fields: {', '.join(missing_primary_fields)}")
        if any(not fields_by_id[field_id].is_primary_key for field_id in self.primary_key_fields):
            raise ValueError("primary_key_fields must reference fields marked as primary keys")
        return self


class MentionOptionHoverField(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str = Field(min_length=1, max_length=80)
    value: str = Field(min_length=1, max_length=240)


class MentionOptionHover(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    fields: list[MentionOptionHoverField] = Field(min_length=1, max_length=6)


class MentionOption(BaseModel):
    id: str
    name: str
    subtitle: str | None = None
    icon: str | None = None
    icon_color: str | None = None
    hover: MentionOptionHover | None = Field(default=None, exclude_if=lambda value: value is None)
    metadata: dict[str, Any] = Field(default_factory=dict)


class MentionHydrationResult(BaseModel):
    id: str
    name: str
    fields: dict[str, Any] = Field(default_factory=dict)
    content: str | None = None
