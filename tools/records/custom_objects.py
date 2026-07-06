from __future__ import annotations

import json
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

from framework.context.tool_context import ensure_request_cache
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.utils.graphql_helper import execute_graphql, extract_graphql_payload
from framework.utils.validation import require_non_empty_str_tool as _require_non_empty_string
from tools.records.field_mapping import SortOrder
from tools.records.queries import (
    CUSTOM_OBJECT_SCHEMA_QUERY,
    CUSTOM_OBJECT_SCHEMAS_QUERY,
)

logger = get_logger()

CustomObjectFilterOperator = Literal[
    "between",
    "contains",
    "ends_with",
    "eq",
    "gt",
    "gte",
    "in",
    "is",
    "is_empty",
    "is_not",
    "is_not_empty",
    "lt",
    "lte",
    "neq",
    "not_contains",
    "not_in",
    "starts_with",
]

CustomObjectFilterJoin = Literal["and", "or"]

CUSTOM_OBJECT_FILTER_GROUP_KEYS = frozenset({"filters", "join"})

CUSTOM_OBJECT_FILTER_LEAF_KEYS = frozenset(
    {
        "field",
        "operator",
        "value",
        "value2",
    }
)

CUSTOM_OBJECT_FILTER_OPERATORS = frozenset(get_args(CustomObjectFilterOperator))

CUSTOM_OBJECT_FILTER_NO_VALUE_OPERATORS = frozenset({"is_empty", "is_not_empty"})

CUSTOM_OBJECT_SORTING_KEYS = frozenset({"field", "order"})

CUSTOM_OBJECT_VALID_OPERATORS_MESSAGE = ", ".join(sorted(CUSTOM_OBJECT_FILTER_OPERATORS))


class CustomObjectFilterNode(BaseModel):
    """Structured custom-object filter node exposed in the tool schema."""

    model_config = ConfigDict(extra="forbid")

    field: str | None = Field(
        default=None,
        description="Custom object field id from list_custom_object_schemas.",
    )
    operator: CustomObjectFilterOperator | None = Field(
        default=None,
        description=(
            "Filter operator: eq, neq, gt, gte, lt, lte, contains, not_contains, starts_with, "
            "ends_with, in, not_in, between, is, is_not, is_empty, or is_not_empty."
        ),
    )
    value: Any = Field(default=None, description="Filter value for operators that require one.")
    value2: Any = Field(default=None, description="Upper-bound value for between filters.")
    join: CustomObjectFilterJoin | None = Field(default=None, description="Nested filter join, either and or or.")
    filters: list[CustomObjectFilterNode] | None = Field(
        default=None,
        description="Nested custom object filters joined by the join value.",
    )


class CustomObjectSorting(BaseModel):
    """Structured custom-object sorting spec exposed in the tool schema."""

    model_config = ConfigDict(extra="forbid")

    field: str = Field(description="Custom object field id from list_custom_object_schemas.")
    order: SortOrder = Field(description="Sort order, either asc or desc.")


CustomObjectFilterNode.model_rebuild()


def _ensure_custom_schema_cache() -> dict[str, Any]:
    request_cache = ensure_request_cache()
    cache = request_cache.get("records_custom_object_schemas")
    if not isinstance(cache, dict):
        cache = {}
        request_cache["records_custom_object_schemas"] = cache
    return cache


def _custom_object_schema_fields(schema: dict[str, Any]) -> list[dict[str, Any]]:
    settings = schema.get("settings")
    if not isinstance(settings, dict):
        return []
    raw_fields = settings.get("fields")
    if not isinstance(raw_fields, list):
        return []

    fields: list[dict[str, Any]] = []
    for raw_field in raw_fields:
        if not isinstance(raw_field, dict):
            continue
        field_id = raw_field.get("id")
        if not isinstance(field_id, str) or not field_id.strip():
            continue
        column_schema = raw_field.get("columnSchema")
        field_type = None
        if isinstance(column_schema, dict):
            field_type = column_schema.get("value")
        fields.append(
            {
                "id": field_id.strip(),
                "label": raw_field.get("name") or raw_field.get("label") or field_id.strip(),
                "type": field_type or raw_field.get("typeLabel") or raw_field.get("type") or "string",
                "original_name": raw_field.get("originalName"),
            }
        )
    return fields


def _compact_custom_object_schema(schema: dict[str, Any], *, include_fields: bool) -> dict[str, Any]:
    fields = _custom_object_schema_fields(schema)
    compact: dict[str, Any] = {
        "uuid": schema.get("uuid"),
        "name": schema.get("name"),
        "slug": schema.get("slug"),
        "upload_type": schema.get("uploadType"),
        "parent_schema": schema.get("parentSchema"),
        "hidden": schema.get("hidden"),
        "field_count": len(fields),
    }
    if include_fields:
        compact["fields"] = fields

    child_schemas = schema.get("childSchemas")
    if isinstance(child_schemas, list) and child_schemas:
        compact["child_schemas"] = [
            _compact_custom_object_schema(child_schema, include_fields=include_fields)
            for child_schema in child_schemas
            if isinstance(child_schema, dict)
        ]
    return compact


def _walk_custom_object_schemas(schemas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    flattened: list[dict[str, Any]] = []
    for schema in schemas:
        if not isinstance(schema, dict):
            continue
        flattened.append(schema)
        child_schemas = schema.get("childSchemas")
        if isinstance(child_schemas, list):
            flattened.extend(_walk_custom_object_schemas([child for child in child_schemas if isinstance(child, dict)]))
    return flattened


async def _load_custom_object_schemas(
    *,
    parent_schema_uuid: str | None,
    tool_name: str,
) -> list[dict[str, Any]]:
    cache = _ensure_custom_schema_cache()
    cache_key = f"list:{parent_schema_uuid or '_root'}"
    cached = cache.get(cache_key)
    if isinstance(cached, list):
        logger.debug(
            "Custom object schema cache hit",
            event="records.custom_object_schema_cache_hit",
            data={"cache_key": cache_key, "schema_count": len(cached)},
        )
        return cached

    input_payload: dict[str, Any] = {}
    if parent_schema_uuid is not None:
        input_payload["parentSchema"] = parent_schema_uuid

    response = await execute_graphql(
        "EntitySchemas",
        CUSTOM_OBJECT_SCHEMAS_QUERY,
        {"input": input_payload},
        tool_name=tool_name,
    )
    payload = extract_graphql_payload(response, "entitySchemas", tool_name=tool_name)
    if not isinstance(payload, list):
        raise ToolError("Expected entitySchemas to return a list", tool_name=tool_name)

    schemas = [schema for schema in payload if isinstance(schema, dict)]
    cache[cache_key] = schemas
    for schema in _walk_custom_object_schemas(schemas):
        schema_uuid = schema.get("uuid")
        schema_slug = schema.get("slug")
        if isinstance(schema_uuid, str):
            cache[f"uuid:{schema_uuid}"] = schema
        if isinstance(schema_slug, str):
            cache[f"slug:{schema_slug}"] = schema
    return schemas


async def _load_custom_object_schema_by_uuid(schema_uuid: str, *, tool_name: str) -> dict[str, Any]:
    cache = _ensure_custom_schema_cache()
    cached = cache.get(f"uuid:{schema_uuid}")
    if isinstance(cached, dict):
        return cached

    response = await execute_graphql(
        "EntitySchema",
        CUSTOM_OBJECT_SCHEMA_QUERY,
        {"uuid": schema_uuid},
        tool_name=tool_name,
    )
    payload = extract_graphql_payload(response, "entitySchema", tool_name=tool_name)
    if not isinstance(payload, dict):
        raise ToolError(f"No custom object schema found for entity_uuid `{schema_uuid}`", tool_name=tool_name)

    cache[f"uuid:{schema_uuid}"] = payload
    schema_slug = payload.get("slug")
    if isinstance(schema_slug, str):
        cache[f"slug:{schema_slug}"] = payload
    return payload


async def _resolve_custom_object_schema(
    *,
    entity_uuid: str | None,
    schema_slug: str | None,
    tool_name: str,
) -> dict[str, Any]:
    if entity_uuid is not None and schema_slug is not None:
        raise ToolError("Provide entity_uuid or schema_slug, not both", tool_name=tool_name)
    if entity_uuid is not None:
        normalized_uuid = _require_non_empty_string(entity_uuid, field_name="entity_uuid", tool_name=tool_name)
        return await _load_custom_object_schema_by_uuid(normalized_uuid, tool_name=tool_name)
    if schema_slug is None:
        raise ToolError("Provide entity_uuid or schema_slug", tool_name=tool_name)

    normalized_slug = _require_non_empty_string(schema_slug, field_name="schema_slug", tool_name=tool_name)
    cache = _ensure_custom_schema_cache()
    cached = cache.get(f"slug:{normalized_slug}")
    if isinstance(cached, dict):
        return cached

    schemas = await _load_custom_object_schemas(parent_schema_uuid=None, tool_name=tool_name)
    for schema in _walk_custom_object_schemas(schemas):
        if schema.get("slug") == normalized_slug:
            return schema
    raise ToolError(f"No custom object schema found for schema_slug `{schema_slug}`", tool_name=tool_name)


def _require_json_compatible(value: Any, *, field_name: str, tool_name: str) -> None:
    try:
        serialized = json.dumps(value)
    except (TypeError, ValueError) as exc:
        raise ToolError(f"{field_name} must be JSON-serializable", tool_name=tool_name) from exc
    if len(serialized) > 30_000:
        raise ToolError(f"{field_name} is too large", tool_name=tool_name)


def _custom_object_field_ids(schema: dict[str, Any]) -> set[str]:
    return {field["id"] for field in _custom_object_schema_fields(schema)}


def _extract_custom_filter_field(raw_filter: dict[str, Any]) -> str | None:
    raw_field = raw_filter.get("field")
    if isinstance(raw_field, str):
        return raw_field
    return None


def _custom_object_filter_node_to_dict(node: Any) -> Any:
    if isinstance(node, CustomObjectFilterNode):
        return node.model_dump(exclude_none=True)
    if isinstance(node, list):
        return [_custom_object_filter_node_to_dict(item) for item in node]
    if not isinstance(node, dict):
        return node
    return {key: _custom_object_filter_node_to_dict(value) for key, value in node.items() if value is not None}


def _validate_custom_filter_operator(node: dict[str, Any], *, tool_name: str) -> str:
    operator = _require_non_empty_string(node.get("operator"), field_name="operator", tool_name=tool_name)
    if operator not in CUSTOM_OBJECT_FILTER_OPERATORS:
        raise ToolError(
            f"Unsupported custom object filter operator `{operator}`. "
            f"Valid operators: {CUSTOM_OBJECT_VALID_OPERATORS_MESSAGE}",
            tool_name=tool_name,
        )
    return operator


def _validate_custom_filter_values(node: dict[str, Any], *, operator: str, tool_name: str) -> None:
    has_value = "value" in node
    has_value2 = "value2" in node
    if operator in CUSTOM_OBJECT_FILTER_NO_VALUE_OPERATORS:
        if has_value or has_value2:
            raise ToolError(f"operator `{operator}` does not accept value or value2", tool_name=tool_name)
        return
    if "value" not in node:
        raise ToolError(f"operator `{operator}` requires value", tool_name=tool_name)
    if operator in {"in", "not_in"} and (not isinstance(node["value"], list) or not node["value"]):
        raise ToolError(f"operator `{operator}` requires a non-empty list value", tool_name=tool_name)
    if operator == "between":
        if "value2" not in node:
            raise ToolError("operator `between` requires value2", tool_name=tool_name)
    elif has_value2:
        raise ToolError(f"operator `{operator}` does not accept value2", tool_name=tool_name)


def _custom_object_filters_supported(schema: dict[str, Any]) -> bool:
    return schema.get("uploadType") in {"zero-copy", "hotglue"}


def _build_custom_object_filters(
    filters: CustomObjectFilterNode | dict[str, Any] | None,
    schema: dict[str, Any],
    *,
    tool_name: str,
) -> dict[str, Any] | None:
    if filters is None:
        return None
    if not _custom_object_filters_supported(schema):
        raise ToolError(
            "filters are supported only for zero-copy or hotglue custom object schemas",
            tool_name=tool_name,
        )
    filters = _custom_object_filter_node_to_dict(filters)
    if not isinstance(filters, dict):
        raise ToolError("filters must be an object", tool_name=tool_name)
    _require_json_compatible(filters, field_name="filters", tool_name=tool_name)

    valid_fields = _custom_object_field_ids(schema)

    def build_node(node: Any) -> dict[str, Any]:
        node = _custom_object_filter_node_to_dict(node)
        if not isinstance(node, dict):
            raise ToolError("Each custom object filter must be an object", tool_name=tool_name)

        nested_filters = node.get("filters")
        if nested_filters is not None:
            unknown_keys = set(node) - CUSTOM_OBJECT_FILTER_GROUP_KEYS
            if unknown_keys:
                formatted_keys = ", ".join(sorted(unknown_keys))
                raise ToolError(
                    f"Unsupported custom object filter group key(s): {formatted_keys}",
                    tool_name=tool_name,
                )
            raw_join = node.get("join")
            if raw_join is not None and raw_join not in {"and", "or"}:
                raise ToolError("filter join must be 'and' or 'or'", tool_name=tool_name)
            if not isinstance(nested_filters, list):
                raise ToolError("filters.filters must be a list", tool_name=tool_name)
            if not nested_filters:
                raise ToolError("filters.filters must not be empty", tool_name=tool_name)
            return {
                "join": raw_join or "and",
                "filters": [build_node(nested_filter) for nested_filter in nested_filters],
            }

        unknown_keys = set(node) - CUSTOM_OBJECT_FILTER_LEAF_KEYS
        if unknown_keys:
            formatted_keys = ", ".join(sorted(unknown_keys))
            raise ToolError(
                f"Unsupported custom object filter key(s): {formatted_keys}",
                tool_name=tool_name,
            )

        field_id = _extract_custom_filter_field(node)
        if field_id is None:
            raise ToolError("Each custom object filter must include a field", tool_name=tool_name)
        if valid_fields and field_id not in valid_fields:
            raise ToolError(
                f"Unknown custom object filter field `{field_id}`. "
                "Call list_custom_object_schemas(entity_uuid=...) for valid field ids.",
                tool_name=tool_name,
            )
        operator = _validate_custom_filter_operator(node, tool_name=tool_name)
        _validate_custom_filter_values(node, operator=operator, tool_name=tool_name)
        return {**node, "operator": operator}

    normalized = build_node(filters)
    if "filters" not in normalized:
        return {"join": "and", "filters": [normalized]}
    return normalized


def _build_custom_object_sorting(
    sorting: CustomObjectSorting | dict[str, Any] | None,
    schema: dict[str, Any],
    *,
    tool_name: str,
) -> dict[str, str] | None:
    if sorting is None:
        return None
    if isinstance(sorting, CustomObjectSorting):
        sorting = sorting.model_dump()
    if not isinstance(sorting, dict):
        raise ToolError("sorting must be an object", tool_name=tool_name)
    _require_json_compatible(sorting, field_name="sorting", tool_name=tool_name)

    unknown_keys = set(sorting) - CUSTOM_OBJECT_SORTING_KEYS
    if unknown_keys:
        formatted_keys = ", ".join(sorted(unknown_keys))
        raise ToolError(f"Unsupported custom object sorting key(s): {formatted_keys}", tool_name=tool_name)

    valid_fields = _custom_object_field_ids(schema)
    field_id = _require_non_empty_string(sorting.get("field"), field_name="sorting.field", tool_name=tool_name)
    if valid_fields and field_id not in valid_fields:
        raise ToolError(f"Unknown custom object sort field `{field_id}`", tool_name=tool_name)

    direction = sorting.get("order")
    if not isinstance(direction, str) or direction not in {"asc", "desc"}:
        raise ToolError("sorting.order must be 'asc' or 'desc'", tool_name=tool_name)
    return {field_id: direction}


def _validate_custom_object_projection(
    fields: list[str] | None,
    schema: dict[str, Any],
    *,
    tool_name: str,
) -> list[str] | None:
    if fields is None:
        return None
    if not isinstance(fields, list):
        raise ToolError("fields must be a list of field IDs", tool_name=tool_name)
    valid_fields = _custom_object_field_ids(schema)
    normalized: list[str] = []
    seen: set[str] = set()
    for raw_field in fields:
        field_id = _require_non_empty_string(raw_field, field_name="fields[]", tool_name=tool_name)
        if valid_fields and field_id not in valid_fields:
            raise ToolError(f"Unknown custom object projection field `{field_id}`", tool_name=tool_name)
        if field_id in seen:
            raise ToolError(f"fields contains duplicate field ID `{field_id}`", tool_name=tool_name)
        seen.add(field_id)
        normalized.append(field_id)
    if len(normalized) > 50:
        raise ToolError("fields must contain 50 or fewer field IDs", tool_name=tool_name)
    return normalized


def _project_custom_object_record(record: Any, fields: list[str] | None) -> Any:
    if fields is None or not isinstance(record, dict):
        return record
    data = record.get("data")
    if not isinstance(data, dict):
        return record
    projected = {field: data.get(field) for field in fields if field in data}
    return {
        key: value
        for key, value in {
            "uuid": record.get("uuid"),
            "schemaUuid": record.get("schemaUuid"),
            "primaryId": record.get("primaryId"),
            "parentId": record.get("parentId"),
            "data": projected,
        }.items()
        if value is not None
    }
