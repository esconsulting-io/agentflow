"""Shared utility for reading and writing account custom field values via GQL."""

from __future__ import annotations

from framework.context.tool_context import ensure_request_cache
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.utils.graphql_helper import execute_graphql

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

# Sentinel cached when ``FieldByName`` returns no field, so a missing-field
# verdict for ``field_name`` is short-circuited on later calls in the same
# request instead of re-querying the GraphQL API. The read path in
# ``_resolve_field_id`` relies on this sentinel being falsy: ``cached or None``
# maps the empty string back to None for callers, while a real (truthy) UUID
# returns as-is.
_FIELD_MISSING = ""

_REQUEST_CACHE_FIELD_IDS_KEY = "account_field_ids"


def _ensure_field_id_cache() -> dict[str, str]:
    request_cache = ensure_request_cache()
    cache = request_cache.get(_REQUEST_CACHE_FIELD_IDS_KEY)
    if not isinstance(cache, dict):
        cache = {}
        request_cache[_REQUEST_CACHE_FIELD_IDS_KEY] = cache
    return cache


async def _resolve_field_id(field_name: str, *, tool_name: str) -> str | None:
    """Resolve a field name to its UUID, using a request-scoped cache.

    The request cache is bound to the current execution context (one mapping
    per request/tool-task root) so different tenants in the same worker process
    never share field-id entries, and a stale entry can only outlive its own
    request — not the worker.
    """
    cache = _ensure_field_id_cache()
    cached = cache.get(field_name)
    if cached is not None:
        return cached or None

    field_data = await execute_graphql(
        "FieldByName",
        FIELD_LOOKUP_QUERY,
        {"name": field_name, "objectType": "accounts"},
        tool_name=tool_name,
    )
    field = (field_data or {}).get("fieldByName")
    if not field or not field.get("id"):
        cache[field_name] = _FIELD_MISSING
        return None
    field_id = str(field["id"])
    cache[field_name] = field_id
    return field_id


async def read_account_field(
    account_id: str,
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
                    "objectUuid": account_id,
                }
            },
            tool_name=tool_name,
        )
        result = (data or {}).get("getFieldObjectValue")
        if not result:
            return None
        return result.get("value")
    except (RuntimeError, ValueError, KeyError) as e:
        logger.warning(f"Failed to read field {field_name} for account {account_id}: {e}")
        return None


async def write_account_field(
    account_id: str,
    field_name: str,
    value: str,
    *,
    tool_name: str = "field_writer",
) -> None:
    """Write a value to an account custom field via GQL.

    Caches field ID lookups in the request-scoped cache so repeated writes in
    the same request reuse a single ``FieldByName`` query.

    Raises when persistence fails so callers can log and surface real write
    failures instead of silently pretending the cache was saved.
    """
    field_id = await _resolve_field_id(field_name, tool_name=tool_name)
    if not field_id:
        raise ToolError(
            f"Field {field_name} not found for account writeback.",
            tool_name=tool_name,
            error_type="NOT_FOUND",
        )

    response = await execute_graphql(
        "UpsertFieldObjectValue",
        UPSERT_FIELD_VALUE_MUTATION,
        {
            "input": {
                "fieldUuid": field_id,
                "objectType": "accounts",
                "objectUuid": account_id,
                "value": value,
            }
        },
        tool_name=tool_name,
    )
    payload = (response or {}).get("upsertFieldObjectValue") or {}
    if not payload.get("success"):
        raise ToolError(
            f"Failed to persist {field_name} for account {account_id}.",
            tool_name=tool_name,
            error_type="WRITE_FAILED",
        )
