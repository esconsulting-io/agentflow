"""Shared utility for reading and writing account custom field values via GQL."""

from __future__ import annotations

from typing import Any

from framework.context.tool_context import get_tenant_id
from framework.logging.enhanced_logger import get_logger
from tools.internal.graphql_helper import execute_graphql

logger = get_logger()

UPSERT_FIELD_VALUE_MUTATION = """\
mutation UpsertFieldObjectValue($input: UpsertFieldObjectValueInput!) {
  upsertFieldObjectValue(input: $input) {
    success
  }
}"""

FIELD_LOOKUP_QUERY = """\
query FieldByName($name: String!, $objectType: String!) {
  fieldByName(name: $name, objectType: $objectType) {
    id
  }
}"""

GET_FIELD_VALUE_QUERY = """\
query GetFieldObjectValue($input: GetFieldObjectValueInput!) {
  getFieldObjectValue(input: $input) {
    value
  }
}"""

_field_id_cache: dict[tuple[str, str], str] = {}


async def _resolve_field_id(field_name: str, *, tool_name: str) -> str | None:
    """Resolve a field name to its UUID, using in-process cache."""
    tenant_id = get_tenant_id() or "_"
    cache_key = (tenant_id, field_name)
    field_id = _field_id_cache.get(cache_key)
    if field_id:
        return field_id

    field_data = await execute_graphql(
        "FieldByName",
        FIELD_LOOKUP_QUERY,
        {"name": field_name, "objectType": "accounts"},
        tool_name=tool_name,
    )
    field = (field_data or {}).get("fieldByName")
    if not field or not field.get("id"):
        return None
    field_id = str(field["id"])
    _field_id_cache[cache_key] = field_id
    return field_id


async def read_account_field(
    account_uuid: str,
    field_name: str,
    *,
    tool_name: str = "field_reader",
) -> str | None:
    """Read a value from an account custom field via GQL.

    Returns the string value, or None if the field or value does not exist.
    Failures are logged and return None.
    """
    try:
        field_id = await _resolve_field_id(field_name, tool_name=tool_name)
        if not field_id:
            return None

        data = await execute_graphql(
            "GetFieldObjectValue",
            GET_FIELD_VALUE_QUERY,
            {
                "input": {
                    "fieldUuid": field_id,
                    "objectType": "accounts",
                    "objectUuid": account_uuid,
                }
            },
            tool_name=tool_name,
        )
        result = (data or {}).get("getFieldObjectValue")
        if not result:
            return None
        return result.get("value")
    except Exception as e:
        logger.warning("Failed to read field %s for account %s: %s", field_name, account_uuid, e)
        return None


async def write_account_field(
    account_uuid: str,
    field_name: str,
    value: str,
    *,
    tool_name: str = "field_writer",
) -> None:
    """Write a value to an account custom field via GQL.

    Caches field ID lookups in-process to avoid repeated queries.
    Failures are logged and swallowed -- callers should not depend on success.
    """
    try:
        field_id = await _resolve_field_id(field_name, tool_name=tool_name)
        if not field_id:
            logger.warning("Field %s not found, skipping write", field_name)
            return

        await execute_graphql(
            "UpsertFieldObjectValue",
            UPSERT_FIELD_VALUE_MUTATION,
            {
                "input": {
                    "fieldUuid": field_id,
                    "objectType": "accounts",
                    "objectUuid": account_uuid,
                    "value": value,
                }
            },
            tool_name=tool_name,
        )
    except Exception as e:
        logger.warning("Failed to write field %s for account %s: %s", field_name, account_uuid, e)
