from __future__ import annotations

from typing import Any, Literal, cast, get_args

from framework.exceptions import ToolError
from framework.utils.validation import (
    validate_exact_string,
    validate_integer_range,
)

RecordObjectType = Literal["accounts", "contacts", "opportunities"]

FieldKind = Literal["builtin", "custom", "metric"]

SortOrder = Literal["asc", "desc"]

RECORD_OFFSET_MAX = 10_000

_RECORD_OBJECT_TYPE_VALUES: frozenset[str] = frozenset(get_args(RecordObjectType))
_OPTION_FIELD_TYPES = frozenset(
    {
        "array",
        "multiselect",
        "picklist",
    }
)


def _require_limit(limit: int, *, tool_name: str, max_limit: int = 100) -> int:
    return validate_integer_range(
        limit,
        field_name="limit",
        tool_name=tool_name,
        minimum=1,
        maximum=max_limit,
    )


def _require_offset(offset: int, *, tool_name: str) -> int:
    return validate_integer_range(
        offset,
        field_name="offset",
        tool_name=tool_name,
        minimum=0,
        maximum=RECORD_OFFSET_MAX,
    )


def _validate_object_type(value: str, *, tool_name: str) -> RecordObjectType:
    raw_value = validate_exact_string(value, field_name="object_type", tool_name=tool_name)
    if raw_value not in _RECORD_OBJECT_TYPE_VALUES:
        raise ToolError(
            "object_type must be one of: accounts, contacts, opportunities",
            tool_name=tool_name,
        )
    return cast(RecordObjectType, raw_value)


def _validate_object_types(
    objects: list[RecordObjectType],
    *,
    tool_name: str,
) -> list[RecordObjectType]:
    if not isinstance(objects, list) or len(objects) == 0:
        raise ToolError(
            "objects must be a non-empty list",
            tool_name=tool_name,
        )

    object_types: list[RecordObjectType] = []
    for raw_value in objects:
        object_type = _validate_object_type(raw_value, tool_name=tool_name)
        if object_type not in object_types:
            object_types.append(object_type)
    return object_types


def _record_object_type_or_none(value: Any) -> RecordObjectType | None:
    if isinstance(value, str) and value in _RECORD_OBJECT_TYPE_VALUES:
        return cast(RecordObjectType, value)
    return None


def _infer_unambiguous_record_object_type(
    requested_object_types: list[RecordObjectType],
    records: list[dict[str, Any]],
) -> RecordObjectType | None:
    if len(requested_object_types) == 1:
        return requested_object_types[0]

    observed_object_types = {
        object_type
        for record in records
        if (object_type := _record_object_type_or_none(record.get("object_type"))) is not None
    }
    if len(observed_object_types) == 1:
        return next(iter(observed_object_types))
    return None


def _validate_rep_ids(
    rep_ids: list[str] | None,
    *,
    tool_name: str,
) -> list[str] | None:
    if rep_ids is None:
        return None
    if not isinstance(rep_ids, list):
        raise ToolError("rep_ids must be a list of strings", tool_name=tool_name)

    validated_rep_ids: list[str] = []
    for rep_id in rep_ids:
        validated_rep_ids.append(validate_exact_string(rep_id, field_name="rep_ids[]", tool_name=tool_name))
    return validated_rep_ids


def _validate_email(value: str, *, field_name: str, tool_name: str) -> str:
    email = validate_exact_string(value, field_name=field_name, tool_name=tool_name)
    local, separator, domain = email.partition("@")
    if not local or separator != "@" or "." not in domain or domain.startswith(".") or domain.endswith("."):
        raise ToolError(f"{field_name} must be a valid email address", tool_name=tool_name)
    return email


def _validate_optional_field_kind(
    field_kind: str | None,
    *,
    tool_name: str,
) -> FieldKind | None:
    if field_kind is not None:
        raw_value = validate_exact_string(field_kind, field_name="field_kind", tool_name=tool_name)
        if raw_value not in {"builtin", "custom", "metric"}:
            raise ToolError(
                "field_kind must be one of: builtin, custom, metric",
                tool_name=tool_name,
            )
        return cast(FieldKind, raw_value)
    return None


def _lower_string(value: Any) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def _mapping_type_name(mapping: dict[str, Any] | None) -> str:
    if not isinstance(mapping, dict):
        return ""
    raw_type = mapping.get("type") or mapping.get("rawType")
    return _lower_string(raw_type)


def _mapping_name(mapping: dict[str, Any] | None) -> str:
    if not isinstance(mapping, dict):
        return ""
    raw_name = mapping.get("name")
    return raw_name.strip() if isinstance(raw_name, str) else ""


def _is_initiative_mapping(mapping: dict[str, Any] | None) -> bool:
    field_type = _mapping_type_name(mapping)
    return field_type == "initiativecompliance"


def _is_score_mapping(mapping: dict[str, Any] | None) -> bool:
    field_type = _mapping_type_name(mapping)
    field_name = _mapping_name(mapping)
    return field_type in {"engagementscore", "engagementscorev2", "engagementscorev3"} or field_name.startswith(
        "score_"
    )


def _is_churn_likelihood_mapping(mapping: dict[str, Any] | None) -> bool:
    field_type = _mapping_type_name(mapping)
    return field_type == "churnlikelihood" or _mapping_name(mapping) == "churn_likelihood_score"


def _is_metric_mapping(mapping: dict[str, Any] | None) -> bool:
    if not isinstance(mapping, dict):
        return False
    if _is_initiative_mapping(mapping) or _is_score_mapping(mapping) or _is_churn_likelihood_mapping(mapping):
        return True
    if mapping.get("readonly") is not True:
        return False
    return (
        bool(mapping.get("systemLocked"))
        or _lower_string(mapping.get("category")) == "metric"
        or mapping.get("aggregateChildren") is True
    )


def _initiative_path(field_name: str, suffix: str) -> str:
    return f"initiatives.{field_name.removeprefix('initiative_')}.{suffix}"


def _score_path(field_name: str, suffix: str = "finalScore") -> str:
    return f"engagementScores.{field_name.removeprefix('score_')}.{suffix}"


def _metric_value_path(field_name: str, field_metadata: dict[str, Any] | None) -> str:
    if isinstance(field_metadata, dict) and field_metadata.get("aggregateChildren") is True:
        return f"metricsAggregated.{field_name}.value"
    return f"metrics.{field_name}.value"


def _metric_sorting_config(field_name: str, field_metadata: dict[str, Any] | None, order: SortOrder) -> dict[str, Any]:
    if _is_initiative_mapping(field_metadata):
        return {"field": _initiative_path(field_name, "meetsThreshold"), "order": order}
    if _is_score_mapping(field_metadata):
        return {"field": _score_path(field_name), "order": order}
    if _is_churn_likelihood_mapping(field_metadata):
        return {"field": "metrics.churnLikelihood.churn_score", "order": order}
    if isinstance(field_metadata, dict) and field_metadata.get("aggregateChildren") is True:
        return {
            "field": f"metricsAggregated.{field_name}.value",
            "fallbackField": f"metrics.{field_name}.value",
            "order": order,
        }
    return {"field": f"metrics.{field_name}.value", "order": order}


def _custom_field_type_name(field_metadata: dict[str, Any] | None) -> str:
    return _mapping_type_name(field_metadata)


def _custom_field_uses_keyword_value(field_metadata: dict[str, Any] | None) -> bool:
    field_type = _custom_field_type_name(field_metadata)
    non_keyword_types = {
        "bool",
        "boolean",
        "checkbox",
        "currency",
        "date",
        "datetime",
        "decimal",
        "double",
        "float",
        "int",
        "integer",
        "number",
        "percent",
        "timestamp",
    }
    if field_type in non_keyword_types:
        return False
    text_like_types = {
        "dropdown",
        "email",
        "enum",
        "keyword",
        "long_text",
        "picklist",
        "phone",
        "select",
        "single_select",
        "string",
        "text",
        "textarea",
        "url",
    }
    return field_type in text_like_types


def _custom_field_value_path(field_name: str, field_metadata: dict[str, Any] | None, *, exact: bool) -> str:
    path = f"customFields.{field_name}.value"
    if exact and _custom_field_uses_keyword_value(field_metadata):
        return f"{path}.keyword"
    return path


def _field_options_from_metadata(metadata: Any, *, field_name: Any) -> list[dict[str, Any]] | None:
    if metadata is None:
        return None
    if not isinstance(metadata, dict):
        raise ToolError(
            f"Field `{field_name}` returned a non-object metadata contract",
            tool_name="get_record_fields",
            error_type="INVALID_RESULT",
        )
    raw_options = metadata.get("options")
    if raw_options is None:
        return None
    if not isinstance(raw_options, list):
        raise ToolError(
            f"Field `{field_name}` returned a non-list options contract",
            tool_name="get_record_fields",
            error_type="INVALID_RESULT",
        )
    if len(raw_options) == 0:
        raise ToolError(
            f"Field `{field_name}` returned an empty options contract",
            tool_name="get_record_fields",
            error_type="INVALID_RESULT",
        )

    options: list[dict[str, Any]] = []
    seen_values: set[str] = set()
    for index, raw_option in enumerate(raw_options):
        if not isinstance(raw_option, dict):
            raise ToolError(
                f"Field `{field_name}` returned a non-object option at index {index}",
                tool_name="get_record_fields",
                error_type="INVALID_RESULT",
            )
        unsupported_keys = set(raw_option) - {"value", "label", "color", "icon"}
        if unsupported_keys:
            unsupported_key = sorted(unsupported_keys)[0]
            raise ToolError(
                f"Field `{field_name}` returned unsupported option field `{unsupported_key}`",
                tool_name="get_record_fields",
                error_type="INVALID_RESULT",
            )
        value = validate_exact_string(
            raw_option.get("value"),
            field_name=f"{field_name}.options[{index}].value",
            tool_name="get_record_fields",
        )
        label = validate_exact_string(
            raw_option.get("label"),
            field_name=f"{field_name}.options[{index}].label",
            tool_name="get_record_fields",
        )
        if value in seen_values:
            raise ToolError(
                f"Field `{field_name}` returned duplicate option value `{value}`",
                tool_name="get_record_fields",
                error_type="INVALID_RESULT",
            )
        seen_values.add(value)
        option: dict[str, Any] = {
            "value": value,
            "label": label,
        }
        for key in ("color", "icon"):
            optional_value = raw_option.get(key)
            if optional_value is not None:
                option[key] = validate_exact_string(
                    optional_value,
                    field_name=f"{field_name}.options[{index}].{key}",
                    tool_name="get_record_fields",
                )
        options.append(option)

    return options


def _field_options_from_mapping(mapping: dict[str, Any]) -> list[dict[str, Any]] | None:
    field_name = require_record_metadata_string(mapping.get("name"), field_name="field mapping name")
    return _field_options_from_metadata(mapping.get("metadata"), field_name=field_name)


def _field_requires_options(field_type: Any) -> bool:
    try:
        exact_field_type = validate_exact_string(
            field_type,
            field_name="field type",
            tool_name="get_record_fields",
        )
    except ToolError as exc:
        raise ToolError(
            "Record metadata returned an invalid field type",
            tool_name="get_record_fields",
            error_type="INVALID_RESULT",
        ) from exc
    return exact_field_type in _OPTION_FIELD_TYPES


def require_record_metadata_string(value: Any, *, field_name: str) -> str:
    try:
        return validate_exact_string(
            value,
            field_name=field_name,
            tool_name="get_record_fields",
        )
    except ToolError as exc:
        raise ToolError(
            f"Record metadata returned an invalid {field_name}",
            tool_name="get_record_fields",
            error_type="INVALID_RESULT",
        ) from exc


def _require_picklist_options(field_name: Any, options: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if options is not None:
        return options
    raise ToolError(
        f"Picklist field `{field_name}` is missing options in record metadata",
        tool_name="get_record_fields",
    )


def _compact_field_mapping(mapping: dict[str, Any]) -> dict[str, Any]:
    field_id = require_record_metadata_string(mapping.get("id"), field_name="field mapping id")
    field_name = require_record_metadata_string(mapping.get("name"), field_name="field mapping name")
    field_label = require_record_metadata_string(mapping.get("label"), field_name="field mapping label")
    field_type = require_record_metadata_string(mapping.get("type"), field_name="field mapping type")
    readonly = mapping.get("readonly")
    is_metric = _is_metric_mapping(mapping)
    field_data: dict[str, Any] = {
        "id": field_id,
        "name": field_name,
        "label": field_label,
        "type": field_type,
        "category": mapping.get("category"),
        "readonly": readonly,
        "system_locked": mapping.get("systemLocked"),
        "field_storage": mapping.get("fieldStorage"),
        "snowflake_column_name": mapping.get("snowflakeColumnName"),
        "aggregate_children": mapping.get("aggregateChildren"),
        "is_metric": is_metric,
    }
    options = _field_options_from_mapping(mapping)
    if _field_requires_options(field_type):
        options = _require_picklist_options(field_name, options)
    if options is not None:
        field_data["options"] = options
    return field_data


def _compact_builtin_field(
    field_definition: dict[str, Any],
    field_mapping: dict[str, Any] | None = None,
) -> dict[str, Any]:
    field_data: dict[str, Any] = {
        "name": field_definition.get("name"),
        "label": field_definition.get("label"),
        "type": field_definition.get("type"),
    }
    if isinstance(field_mapping, dict):
        if field_mapping.get("id") is not None:
            field_data["id"] = field_mapping["id"]
        if field_mapping.get("type") is not None:
            field_data["type"] = field_mapping["type"]
        field_data["readonly"] = field_mapping.get("readonly")
        options = _field_options_from_mapping(field_mapping)
        field_type = field_mapping.get("type") or field_definition.get("type")
        if _field_requires_options(field_type):
            options = _require_picklist_options(field_definition.get("name") or field_mapping.get("name"), options)
        if options is not None:
            field_data["options"] = options
    elif _field_requires_options(field_definition.get("type")):
        _require_picklist_options(field_definition.get("name"), None)
    return field_data


def _find_field_mapping(
    field_mappings: list[dict[str, Any]],
    *,
    field_id: str,
    tool_name: str,
) -> dict[str, Any]:
    field_id = validate_exact_string(field_id, field_name="field_id", tool_name=tool_name)
    for mapping in field_mappings:
        if isinstance(mapping, dict) and str(mapping.get("id")) == field_id:
            return mapping
    raise ToolError(
        f"No field mapping found for field_id `{field_id}`. field_id must be a mapping id from get_record_fields().",
        tool_name=tool_name,
    )
