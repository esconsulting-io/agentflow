from __future__ import annotations

from datetime import date, datetime
import json
from typing import Any

from framework.exceptions import ToolError
from framework.utils.validation import (
    validate_exact_string,
    validate_non_empty_string,
)
from tools._record_metadata import RecordMetadata, load_record_metadata
from tools.records.field_mapping import (
    _field_options_from_mapping,
    _field_requires_options,
    _find_field_mapping,
    _lower_string,
    require_record_metadata_string,
)


def _build_mapping_field_reference(mapping: dict[str, Any]) -> dict[str, Any]:
    field_uuid = require_record_metadata_string(mapping.get("id"), field_name="field mapping id")
    name = require_record_metadata_string(mapping.get("name"), field_name="field mapping name")
    label = require_record_metadata_string(mapping.get("label"), field_name="field mapping label")
    field_type = require_record_metadata_string(mapping.get("type"), field_name="field mapping type")
    return {
        "field_uuid": field_uuid,
        "name": name,
        "label": label,
        "type": field_type,
        "category": mapping.get("category"),
        "readonly": mapping.get("readonly"),
        "system_locked": mapping.get("systemLocked"),
        "aggregate_children": mapping.get("aggregateChildren"),
        "metadata": mapping.get("metadata"),
        "options": mapping.get("options"),
        "permissions": mapping.get("permissions"),
        "source_system": mapping.get("sourceSystem"),
        "source_field_path": mapping.get("sourceFieldPath"),
        "crm_api_field_name": mapping.get("crmApiFieldName"),
        "kind": "mapped",
        "has_mapping": True,
        "field_options": _field_options_from_mapping(mapping),
    }


def _build_builtin_field_reference(field: dict[str, Any]) -> dict[str, Any]:
    name = require_record_metadata_string(field.get("name"), field_name="built-in field name")
    label = require_record_metadata_string(field.get("label"), field_name="built-in field label")
    field_type = require_record_metadata_string(field.get("type"), field_name="built-in field type")
    return {
        "field_uuid": field.get("id"),
        "name": name,
        "label": label,
        "type": field_type,
        "category": field.get("category") or "builtin",
        "readonly": field.get("readonly"),
        "system_locked": field.get("systemLocked"),
        "aggregate_children": field.get("aggregateChildren"),
        "metadata": field.get("metadata"),
        "options": field.get("options"),
        "permissions": field.get("permissions"),
        "kind": "builtin",
        "has_mapping": False,
        "field_options": _field_options_from_mapping(field),
    }


def _resolve_upsert_field_reference(
    field_mappings: list[dict[str, Any]],
    *,
    field_id: str,
    tool_name: str,
) -> dict[str, Any]:
    return _build_mapping_field_reference(_find_field_mapping(field_mappings, field_id=field_id, tool_name=tool_name))


def _metadata_flag_is_true(value: Any, *keys: str) -> bool:
    if not isinstance(value, dict):
        return False
    for key in keys:
        raw_value = value.get(key)
        if raw_value is True:
            return True
        if isinstance(raw_value, str) and raw_value.strip().lower() in {"true", "1", "yes"}:
            return True
    return False


def _metadata_flag_is_false(value: Any, *keys: str) -> bool:
    if not isinstance(value, dict):
        return False
    for key in keys:
        raw_value = value.get(key)
        if raw_value is False:
            return True
        if isinstance(raw_value, str) and raw_value.strip().lower() in {"false", "0", "no"}:
            return True
    return False


def _field_reference_is_readonly(field_reference: dict[str, Any]) -> bool:
    if field_reference.get("readonly") is True:
        return True
    if _lower_string(field_reference.get("category")) == "metric" or field_reference.get("aggregate_children") is True:
        return True

    metadata = field_reference.get("metadata")
    permissions = field_reference.get("permissions")
    if _metadata_flag_is_true(metadata, "readonly", "readOnly", "systemReadonly", "systemReadOnly"):
        return True
    if _metadata_flag_is_true(permissions, "readonly", "readOnly"):
        return True
    return _metadata_flag_is_false(permissions, "write", "writable", "writeable", "editable", "updateable")


def _field_reference_has_crm_mapping(field_reference: dict[str, Any]) -> bool:
    return any(
        isinstance(field_reference.get(key), str) and field_reference[key].strip()
        for key in ("crm_api_field_name", "source_field_path")
    )


def _field_reference_explicitly_allows_write(field_reference: dict[str, Any]) -> bool:
    metadata = field_reference.get("metadata")
    permissions = field_reference.get("permissions")
    return _metadata_flag_is_true(
        metadata,
        "agentWritable",
        "userWritable",
        "writable",
        "writeable",
        "editable",
        "updateable",
    ) or _metadata_flag_is_true(permissions, "write", "writable", "writeable", "editable", "updateable")


def _validate_update_field_reference(field_reference: dict[str, Any], *, tool_name: str) -> None:
    field_name = field_reference.get("name")
    if _field_reference_is_readonly(field_reference):
        raise ToolError(
            f"Field `{field_name}` is readonly",
            tool_name=tool_name,
        )

    if field_reference.get("system_locked") is True and not (
        _field_reference_has_crm_mapping(field_reference) or _field_reference_explicitly_allows_write(field_reference)
    ):
        raise ToolError(
            f"System field `{field_name}` is not writable through update_record_field",
            tool_name=tool_name,
        )


def _field_reference_is_writable(field_reference: dict[str, Any]) -> bool:
    try:
        _validate_update_field_reference(field_reference, tool_name="get_record_fields")
    except ToolError:
        return False
    return not (_field_requires_options(field_reference.get("type")) and not field_reference.get("field_options"))


def _raise_write_field_validation_error(errors: list[str], *, tool_name: str) -> None:
    raise ToolError(
        "Invalid record fields: " + "; ".join(errors),
        tool_name=tool_name,
        is_retryable=False,
        error_type="VALIDATION_ERROR",
    )


def _validate_write_fields_payload(fields: Any, *, tool_name: str) -> dict[str, Any]:
    if not isinstance(fields, dict) or len(fields) == 0:
        raise ToolError(
            "fields must be a non-empty object",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    validated: dict[str, Any] = {}
    errors: list[str] = []
    for raw_name, value in fields.items():
        if not isinstance(raw_name, str):
            errors.append("field names must be strings")
            continue
        try:
            field_name = validate_exact_string(raw_name, field_name="field name", tool_name=tool_name)
        except ToolError as exc:
            errors.append(exc.message)
            continue
        if field_name in validated:
            errors.append(f"`{field_name}` is duplicated")
            continue
        validated[field_name] = value

    if errors:
        _raise_write_field_validation_error(errors, tool_name=tool_name)
    return validated


async def _load_write_field_metadata(
    object_type: str,
    field_keys: list[str],
    *,
    tool_name: str,
) -> RecordMetadata:
    field_ids = [field_key for field_key in field_keys if field_key.isdecimal()]
    field_names = [
        field_key
        for field_key in field_keys
        if field_key not in field_ids and not field_key.startswith(f"builtin:{object_type}:")
    ]
    mappings: list[dict[str, Any]] = []
    object_definition: list[dict[str, Any]] = []
    if field_names:
        mappings, object_definition = await load_record_metadata(
            object_type,
            field_names=field_names,
            tool_name=tool_name,
        )
    if field_ids:
        id_mappings, id_object_definition = await load_record_metadata(
            object_type,
            field_ids=field_ids,
            tool_name=tool_name,
        )
        mappings.extend(id_mappings)
        if not object_definition:
            object_definition = id_object_definition
    if not field_names and not field_ids:
        _, object_definition = await load_record_metadata(
            object_type,
            tool_name=tool_name,
        )
    return mappings, object_definition


async def _coerce_write_fields(
    object_type: str,
    fields: Any,
    *,
    tool_name: str,
    record_metadata: RecordMetadata | None = None,
) -> dict[str, Any]:
    validated_fields = _validate_write_fields_payload(fields, tool_name=tool_name)
    field_names = list(validated_fields)
    field_mappings, object_definition = record_metadata or await _load_write_field_metadata(
        object_type,
        field_names,
        tool_name=tool_name,
    )
    mappings_by_name: dict[str, list[dict[str, Any]]] = {}
    for mapping in field_mappings:
        mappings_by_name.setdefault(mapping["name"], []).append(mapping)
    ambiguous_names = [name for name in field_names if len(mappings_by_name.get(name, ())) > 1]
    if ambiguous_names:
        _raise_write_field_validation_error(
            [f"`{name}` matches multiple field IDs" for name in ambiguous_names],
            tool_name=tool_name,
        )
    mapping_references = {
        name: _build_mapping_field_reference(mappings[0]) for name, mappings in mappings_by_name.items()
    }
    mapping_references_by_id = {
        str(mapping["id"]): _build_mapping_field_reference(mapping) for mapping in field_mappings
    }
    builtin_references = {
        field["name"]: _build_builtin_field_reference(field)
        for field in object_definition
        if field.get("name") in validated_fields
    }
    builtin_references_by_id = {
        f"builtin:{object_type}:{field['name']}": _build_builtin_field_reference(field)
        for field in object_definition
        if f"builtin:{object_type}:{field.get('name')}" in validated_fields
    }

    coerced: dict[str, Any] = {}
    errors: list[str] = []
    for field_name, value in validated_fields.items():
        field_reference = (
            mapping_references_by_id.get(field_name)
            or mapping_references.get(field_name)
            or builtin_references_by_id.get(field_name)
            or builtin_references.get(field_name)
        )
        if field_reference is None:
            errors.append(
                f"`{field_name}` is not a canonical field on {object_type}; "
                "call get_record_fields for writable field names"
            )
            continue
        try:
            _validate_update_field_reference(field_reference, tool_name=tool_name)
            coerced[field_name] = _coerce_update_value(value, field_reference, tool_name=tool_name)
        except ToolError as exc:
            errors.append(f"`{field_name}`: {exc.message}")

    if errors:
        _raise_write_field_validation_error(errors, tool_name=tool_name)
    return coerced


def _field_type_name(field_reference: dict[str, Any]) -> str:
    raw_type = field_reference.get("type")
    if not isinstance(raw_type, str):
        return "text"
    return raw_type.strip().lower().replace("-", "_")


def _option_error(field_name: Any, allowed_values: list[str], *, tool_name: str) -> ToolError:
    preview = ", ".join(allowed_values[:20])
    suffix = "" if len(allowed_values) <= 20 else ", ..."
    return ToolError(
        f"Value for `{field_name}` must be one of: {preview}{suffix}",
        tool_name=tool_name,
    )


def _coerce_picklist_option(value: Any, options: list[dict[str, Any]], field_name: Any, *, tool_name: str) -> str:
    raw_value = validate_non_empty_string(value, field_name="value", tool_name=tool_name)
    value_by_exact = {
        str(option["value"]): str(option["value"]) for option in options if option.get("value") is not None
    }
    label_by_exact = {
        str(option["label"]): str(option["value"])
        for option in options
        if option.get("value") is not None and option.get("label") is not None
    }
    if raw_value in value_by_exact:
        return value_by_exact[raw_value]
    if raw_value in label_by_exact:
        return label_by_exact[raw_value]

    lookup_value = raw_value.lower()
    value_by_lower = {key.lower(): value for key, value in value_by_exact.items()}
    label_by_lower = {key.lower(): value for key, value in label_by_exact.items()}
    if lookup_value in value_by_lower:
        return value_by_lower[lookup_value]
    if lookup_value in label_by_lower:
        return label_by_lower[lookup_value]

    raise _option_error(field_name, list(value_by_exact), tool_name=tool_name)


def _coerce_multiselect_values(value: Any, *, tool_name: str) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ToolError("Use value=None to clear a multiselect field", tool_name=tool_name)
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ToolError("value must be a JSON array for multiselect fields", tool_name=tool_name) from exc
            if not isinstance(parsed, list):
                raise ToolError("value must be a JSON array for multiselect fields", tool_name=tool_name)
            return parsed
        return [stripped]
    raise ToolError("value must be a string or list for multiselect fields", tool_name=tool_name)


def _coerce_number_value(value: Any, field_name: Any, *, integer: bool, tool_name: str) -> str:
    if isinstance(value, bool) or value == "":
        raise ToolError(f"Value for `{field_name}` must be numeric", tool_name=tool_name)
    try:
        numeric_value = float(value)
    except (TypeError, ValueError) as exc:
        raise ToolError(f"Value for `{field_name}` must be numeric", tool_name=tool_name) from exc
    if integer and not numeric_value.is_integer():
        raise ToolError(f"Value for `{field_name}` must be an integer", tool_name=tool_name)
    return str(int(numeric_value)) if integer else str(value).strip()


def _coerce_boolean_value(value: Any, field_name: Any, *, tool_name: str) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    boolean_value = validate_non_empty_string(value, field_name="value", tool_name=tool_name).lower()
    if boolean_value in {"true", "1", "yes"}:
        return "true"
    if boolean_value in {"false", "0", "no"}:
        return "false"
    raise ToolError(f"Value for `{field_name}` must be true or false", tool_name=tool_name)


def _validate_temporal_value(value: str, field_name: Any, *, field_type: str, tool_name: str) -> str:
    try:
        if field_type == "date":
            date.fromisoformat(value)
        else:
            parsed_value = f"{value[:-1]}+00:00" if value.endswith(("Z", "z")) else value
            datetime.fromisoformat(parsed_value)
    except ValueError as exc:
        expected = "YYYY-MM-DD" if field_type == "date" else "an ISO datetime"
        raise ToolError(f"Value for `{field_name}` must be {expected}", tool_name=tool_name) from exc
    return value


def _coerce_update_value(value: Any, field_reference: dict[str, Any], *, tool_name: str) -> str | None:
    if value is None:
        return None

    field_name = field_reference.get("name")
    field_type = _field_type_name(field_reference)
    options = field_reference.get("field_options")

    multiselect_types = {
        "multi_picklist",
        "multi_select",
        "multipicklist",
        "multiselect",
        "multiselect_list",
    }
    picklist_types = {"array", "dropdown", "enum", "picklist", "select", "single_select"}
    numeric_types = {"currency", "decimal", "double", "float", "number", "percent"}
    integer_types = {"int", "integer"}
    boolean_types = {"bool", "boolean", "checkbox"}
    temporal_types = {"date", "datetime", "timestamp"}

    if field_type in multiselect_types:
        if not isinstance(options, list) or len(options) == 0:
            raise ToolError(
                f"Picklist field `{field_name}` is missing options in record metadata",
                tool_name=tool_name,
                is_retryable=False,
                error_type="VALIDATION_ERROR",
            )
        raw_values = _coerce_multiselect_values(value, tool_name=tool_name)
        coerced_values = [
            _coerce_picklist_option(item, options, field_name, tool_name=tool_name) for item in raw_values
        ]
        return json.dumps(coerced_values, separators=(",", ":"))

    if isinstance(value, list):
        raise ToolError(f"Field `{field_name}` does not accept multiple values", tool_name=tool_name)

    if (isinstance(options, list) and options) or field_type in picklist_types:
        if not isinstance(options, list) or len(options) == 0:
            raise ToolError(
                f"Picklist field `{field_name}` is missing options in record metadata",
                tool_name=tool_name,
                is_retryable=False,
                error_type="VALIDATION_ERROR",
            )
        return _coerce_picklist_option(value, options, field_name, tool_name=tool_name)

    if field_type in numeric_types | integer_types:
        return _coerce_number_value(value, field_name, integer=field_type in integer_types, tool_name=tool_name)

    if field_type in boolean_types:
        return _coerce_boolean_value(value, field_name, tool_name=tool_name)

    text_value = str(value).strip() if not isinstance(value, str) else value.strip()
    if not text_value and field_type in temporal_types:
        raise ToolError(f"Use value=None to clear `{field_name}`", tool_name=tool_name)
    if field_type in temporal_types:
        return _validate_temporal_value(text_value, field_name, field_type=field_type, tool_name=tool_name)
    return text_value
