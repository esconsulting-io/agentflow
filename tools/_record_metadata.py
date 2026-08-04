"""Shared field-mapping/metadata helpers.

`getFieldMappings` is needed by both the records tools (which want field
mappings keyed by record object type) and the meetings tools (which want the
`meeting_purpose` field mapping on the `meetings` table). The fetch and
request-scoped cache live here so neither side hand-rolls its own GraphQL
query.
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from framework.context.tool_context import ensure_request_cache
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.utils.graphql_helper import execute_graphql, extract_graphql_payload

logger = get_logger()

# Record object types backed by `getSynclyObjectDefinition`. The meetings table
# also routes through `load_field_mappings`, so callers passing arbitrary
# warehouse table names (e.g. `"meetings"`) accept the wider `str` path.
RecordObjectType = Literal["accounts", "opportunities", "contacts"]

GET_FIELD_MAPPINGS_QUERY = """
query GetFieldMappings($targetTableName: String!) {
  getFieldMappings(targetTableName: $targetTableName) {
    id
    viewType
    name
    label
    category
    objectType
    type
    targetTableName
    fieldStorage
    sourceSystem
    sourceFieldPath
    crmApiFieldName
    snowflakeColumnName
    mysqlColumnName
    isActive
    systemLocked
    options
    permissions
    sourceMetadata
    metadata
    readonly
    aggregateChildren
  }
}
"""

GET_RECORD_METADATA_QUERY = """
query GetRecordFields(
  $targetTableName: String!
  $objectType: String!
  $fieldNames: [String!]
  $fieldIds: [ID!]
) {
  getFieldMappings(
    targetTableName: $targetTableName
    fieldNames: $fieldNames
    fieldIds: $fieldIds
  ) {
    id
    viewType
    name
    label
    category
    objectType
    type
    targetTableName
    fieldStorage
    sourceSystem
    sourceFieldPath
    crmApiFieldName
    snowflakeColumnName
    mysqlColumnName
    isActive
    systemLocked
    options
    permissions
    sourceMetadata
    metadata
    readonly
    aggregateChildren
  }
  getSynclyObjectDefinition(objectType: $objectType) {
    name
    label
    type
    mysqlColumnName
    snowflakeColumnName
  }
}
"""

RecordMetadata = tuple[list[dict[str, Any]], list[dict[str, Any]]]
FieldMappingsCacheValue = list[dict[str, Any]] | asyncio.Task[list[dict[str, Any]]]
RecordMetadataCacheValue = RecordMetadata | asyncio.Task[RecordMetadata]


def _ensure_field_mappings_cache() -> dict[str, FieldMappingsCacheValue]:
    request_cache = ensure_request_cache()
    cache = request_cache.get("record_field_mappings")
    if not isinstance(cache, dict):
        cache = {}
        request_cache["record_field_mappings"] = cache
    return cache


def _ensure_record_metadata_cache() -> dict[str, RecordMetadataCacheValue]:
    request_cache = ensure_request_cache()
    cache = request_cache.get("record_metadata")
    if not isinstance(cache, dict):
        cache = {}
        request_cache["record_metadata"] = cache
    return cache


async def load_field_mappings(
    table_name: str,
    *,
    tool_name: str,
) -> list[dict[str, Any]]:
    """Load `getFieldMappings` for an arbitrary warehouse table, cached per request."""
    cache = _ensure_field_mappings_cache()
    cached = cache.get(table_name)
    if isinstance(cached, asyncio.Task):
        return await cached
    if cached is not None:
        return cached

    async def fetch() -> list[dict[str, Any]]:
        response = await execute_graphql(
            "GetFieldMappings",
            GET_FIELD_MAPPINGS_QUERY,
            {"targetTableName": table_name},
            tool_name=tool_name,
        )
        field_mappings = extract_graphql_payload(
            response,
            "getFieldMappings",
            tool_name=tool_name,
        )
        if not isinstance(field_mappings, list):
            raise ToolError(
                "Expected getFieldMappings to return a list",
                tool_name=tool_name,
            )
        return field_mappings

    task = asyncio.create_task(fetch())
    cache[table_name] = task
    try:
        field_mappings = await task
    except BaseException:
        if cache.get(table_name) is task:
            cache.pop(table_name, None)
        raise
    cache[table_name] = field_mappings
    return field_mappings


async def _fetch_record_metadata(
    object_type: RecordObjectType | str,
    *,
    field_names: list[str] | None = None,
    field_ids: list[str] | None = None,
    tool_name: str,
) -> RecordMetadata:
    response = await execute_graphql(
        "GetRecordFields",
        GET_RECORD_METADATA_QUERY,
        {
            "targetTableName": object_type,
            "objectType": object_type,
            "fieldNames": field_names,
            "fieldIds": field_ids,
        },
        tool_name=tool_name,
    )
    field_mappings = extract_graphql_payload(
        response,
        "getFieldMappings",
        tool_name=tool_name,
    )
    object_definition = extract_graphql_payload(
        response,
        "getSynclyObjectDefinition",
        tool_name=tool_name,
    )
    if not isinstance(field_mappings, list):
        raise ToolError(
            "Expected getFieldMappings to return a list",
            tool_name=tool_name,
        )
    if not isinstance(object_definition, list):
        raise ToolError(
            "Expected getSynclyObjectDefinition to return a list",
            tool_name=tool_name,
        )
    return field_mappings, object_definition


async def load_record_metadata(
    object_type: RecordObjectType | str,
    *,
    field_names: list[str] | None = None,
    field_ids: list[str] | None = None,
    tool_name: str,
) -> RecordMetadata:
    """Load field mappings + object definition for a record object type, cached per request.

    `object_type` is `RecordObjectType` for the records tools (which require a
    valid Syncly object). The wider `str` path exists for the meetings-table
    flow, where the caller has already validated the input upstream.
    """
    if field_names is not None or field_ids is not None:
        return await _fetch_record_metadata(
            object_type,
            field_names=field_names,
            field_ids=field_ids,
            tool_name=tool_name,
        )

    cache = _ensure_record_metadata_cache()
    cached = cache.get(object_type)
    if isinstance(cached, asyncio.Task):
        return await cached
    if cached is not None:
        return cached

    task = asyncio.create_task(_fetch_record_metadata(object_type, tool_name=tool_name))
    cache[object_type] = task
    try:
        metadata = await task
    except BaseException:
        if cache.get(object_type) is task:
            cache.pop(object_type, None)
        raise
    field_mappings, object_definition = metadata
    cache[object_type] = metadata
    # Re-use the field-mappings cache so a later call to load_field_mappings
    # for the same table name doesn't re-fetch.
    field_mappings_cache = _ensure_field_mappings_cache()
    field_mappings_cache.setdefault(object_type, field_mappings)
    logger.debug(
        "Loaded record metadata",
        data={
            "object_type": object_type,
            "field_mapping_count": len(field_mappings),
            "object_definition_count": len(object_definition),
        },
    )
    return metadata


def find_in_list_by_name(
    items: list[dict[str, Any]],
    name: str,
) -> dict[str, Any] | None:
    """Find a dict in a list by case-insensitive name or label match."""
    normalized = name.lower()
    for item in items:
        if not isinstance(item, dict):
            continue
        item_name = item.get("name")
        if isinstance(item_name, str) and item_name.lower() == normalized:
            return item
    for item in items:
        if not isinstance(item, dict):
            continue
        item_label = item.get("label")
        if isinstance(item_label, str) and item_label.lower() == normalized:
            return item
    return None


def find_field_mapping_or_none(
    field_mappings: list[dict[str, Any]],
    *,
    field_name: str,
) -> dict[str, Any] | None:
    result = find_in_list_by_name(field_mappings, field_name)
    if result is not None:
        return result
    normalized = field_name.lower()
    for mapping in field_mappings:
        if not isinstance(mapping, dict):
            continue
        mapping_id = mapping.get("id")
        if mapping_id is not None and str(mapping_id).lower() == normalized:
            return mapping
    return None
