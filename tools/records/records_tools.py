"""
Warehouse-backed records tools for RecordsAgent.

These tools use the API GraphQL layer so request Auth0 context flows through the
shared GraphQL client just like meetings and emails.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Annotated, Any, Literal, cast, get_args

from pydantic import BaseModel, ConfigDict, Field

from framework.base_client import depends_on_client
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.tools.progress import ToolProgress
from framework.tools.streaming import AwaitableToolStream
from framework.utils.graphql_helper import execute_graphql, extract_graphql_payload
from framework.utils.validation import (
    require_non_empty_str_tool as _require_non_empty_string,
    require_unpadded_str_tool as _require_unpadded_string,
)
from tools._record_metadata import (
    find_field_mapping_or_none,
    load_record_metadata,
)
from tools.records.custom_objects import (
    CustomObjectFilterNode,
    CustomObjectSorting,
    _build_custom_object_filters,
    _build_custom_object_sorting,
    _compact_custom_object_schema,
    _load_custom_object_schemas,
    _project_custom_object_record,
    _resolve_custom_object_schema,
    _validate_custom_object_projection,
)
from tools.records.field_mapping import (
    RECORD_OFFSET_MAX,
    FieldKind,
    RecordObjectType,
    SortOrder,
    _compact_builtin_field,
    _compact_field_mapping,
    _find_field_mapping,
    _infer_unambiguous_record_object_type,
    _is_metric_mapping,
    _record_object_type_or_none,
    _require_limit,
    _require_offset,
    _validate_object_type,
    _validate_object_types,
    _validate_rep_ids,
)
from tools.records.queries import (
    BATCH_CREATE_RECORDS_MUTATION,
    BATCH_DELETE_RECORDS_MUTATION,
    BATCH_UPDATE_RECORDS_MUTATION,
    CREATE_CUSTOM_FIELD_MUTATION,
    CREATE_RECORD_MUTATION,
    DELETE_RECORD_MUTATION,
    ENTITY_UPLOADS_QUERY,
    FIELD_BY_NAME_QUERY,
    GET_VIEW_QUERY,
    LIST_VIEWS_QUERY,
    METRIC_DRILLDOWN_QUERY,
    UPDATE_ACCOUNT_OWNER_MUTATION,
    UPDATE_CONTACT_ACCOUNT_MUTATION,
    UPDATE_RECORD_MUTATION,
    UPSERT_FIELD_OBJECT_VALUE_MUTATION,
)
from tools.records.search import (
    RecordFieldFilter,
    _balanced_merge_search_records,
    _get_record_detail,
    _list_records_impl,
    _search_object,
)
from tools.records.value_coercion import (
    _coerce_write_fields,
    _resolve_upsert_field_reference,
)
from tools.records.views import (
    _build_view_filter_logic,
    _build_view_list_records_input,
    _extract_view_columns,
    _extract_view_filters,
    _summarize_view_filter,
    _view_filters_have_grouped_or_logic,
)
from tools.records.writeback import writeback_from_outbox

RECORDS_AGENT_NAME = "RecordsAgent"


logger = get_logger()

RecordSearchLimit = Annotated[int, Field(ge=1, le=50)]
RecordPageLimit = Annotated[int, Field(ge=1, le=100)]
RecordOffset = Annotated[int, Field(ge=0, le=RECORD_OFFSET_MAX)]
_RECORD_FIELDS_DESCRIPTION = (
    "Field name -> new value to persist. Names must be exact built-in or custom field names from the field "
    "registry. Common built-ins include accountName/website for accounts, firstName/lastName/email for contacts, "
    "and opportunityName/stageName/amount/closeDate for opportunities. Call get_record_fields before writes when "
    "adding custom fields or unsure names/options. Do not include non-field prose in fields unless get_record_fields "
    "returns an exact field for it."
)
RecordFields = Annotated[
    dict[str, Any],
    Field(min_length=1, description=_RECORD_FIELDS_DESCRIPTION),
]
BATCH_MAX_ITEMS = 200  # must match BATCH_WRITE_MAX_ITEMS in api/03
BatchCreateItems = Annotated[
    list[RecordFields],
    Field(
        min_length=1,
        max_length=BATCH_MAX_ITEMS,
        description=(
            "One exact field-name map per record to create; include real name fields such as accountName, "
            "firstName/lastName, or opportunityName when available."
        ),
    ),
]
BatchRecordIds = Annotated[
    list[str],
    Field(min_length=1, max_length=BATCH_MAX_ITEMS, description="Record IDs to delete."),
]
CustomFieldType = Literal["text", "number", "boolean", "date", "picklist", "multi_picklist"]
_CUSTOM_FIELD_TYPE_VALUES = frozenset(get_args(CustomFieldType))
_CUSTOM_FIELD_OPTION_TYPES = frozenset({"picklist", "multi_picklist"})
_API_CUSTOM_FIELD_TYPE: dict[CustomFieldType, str] = {
    "text": "text",
    "number": "number",
    "boolean": "boolean",
    "date": "date",
    "picklist": "array",
    "multi_picklist": "multiselect",
}


class BatchRecordUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_id: str = Field(min_length=1, description="Record ID from search_records, list_records, or get_record.")
    fields: RecordFields


BatchUpdateItems = Annotated[
    list[BatchRecordUpdate],
    Field(
        min_length=1,
        max_length=BATCH_MAX_ITEMS,
        description="One record_id plus exact field-name map per record to update.",
    ),
]


def _require_record_write_payload(payload: Any, *, tool_name: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ToolError(f"Expected {tool_name} to return an object", tool_name=tool_name)
    return payload


def _require_response_string(payload: dict[str, Any], key: str, *, tool_name: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise ToolError(f"{tool_name} response did not include {key}", tool_name=tool_name)
    return value


def _record_write_result(
    response: dict[str, Any],
    op_key: str,
    *,
    tool_name: str,
    include_record: bool = True,
) -> dict[str, Any]:
    payload = _require_record_write_payload(
        extract_graphql_payload(response, op_key, tool_name=tool_name),
        tool_name=tool_name,
    )
    result = {
        "success": True,
        "object_type": _require_response_string(payload, "objectType", tool_name=tool_name),
        "record_id": _require_response_string(payload, "recordId", tool_name=tool_name),
        "writeback": writeback_from_outbox(payload.get("outbox"), tool_name=tool_name),
    }
    if include_record:
        result["record"] = payload.get("record")
    return result


def _require_batch_items_count(items: list[Any], *, field_name: str, tool_name: str) -> None:
    if not isinstance(items, list) or len(items) == 0:
        raise ToolError(
            f"{field_name} must include at least one item",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    if len(items) > BATCH_MAX_ITEMS:
        raise ToolError(
            f"{field_name} cannot include more than {BATCH_MAX_ITEMS} items",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )


def _record_name_from_fields(fields: dict[str, Any]) -> str | None:
    first = fields.get("firstName")
    last = fields.get("lastName")
    if isinstance(first, str) or isinstance(last, str):
        full_name = " ".join(part for part in (first, last) if isinstance(part, str) and part.strip()).strip()
        if full_name:
            return full_name
    for key in ("accountName", "opportunityName", "name", "email"):
        value = fields.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _batch_result_with_name(result: dict[str, Any], name: str | None) -> dict[str, Any]:
    if name is None:
        return result
    return {**result, "name": name}


def _batch_summary(requested: int, payload: dict[str, Any], *, tool_name: str) -> dict[str, int]:
    succeeded = payload.get("succeeded")
    failed = payload.get("failed")
    if not isinstance(succeeded, int) or not isinstance(failed, int):
        raise ToolError(f"{tool_name} response did not include server batch counts", tool_name=tool_name)
    return {"requested": requested, "succeeded": succeeded, "failed": failed}


def _translate_batch_results(
    payload_results: Any,
    *,
    names_by_index: dict[int, str | None],
    requested: int,
    tool_name: str,
) -> list[dict[str, Any]]:
    if not isinstance(payload_results, list):
        raise ToolError(f"Expected {tool_name} to return batch results", tool_name=tool_name)
    translated: list[dict[str, Any]] = []
    seen_indices: set[int] = set()
    for raw_result in payload_results:
        if not isinstance(raw_result, dict):
            raise ToolError(f"{tool_name} returned a malformed batch result", tool_name=tool_name)
        raw_index = raw_result.get("index")
        if not isinstance(raw_index, int) or raw_index < 0 or raw_index >= requested:
            raise ToolError(f"{tool_name} returned an invalid batch result index", tool_name=tool_name)
        if raw_index in seen_indices:
            raise ToolError(f"{tool_name} returned duplicate batch result indexes", tool_name=tool_name)
        ok = raw_result.get("ok")
        if not isinstance(ok, bool):
            raise ToolError(f"{tool_name} returned a malformed batch result status", tool_name=tool_name)
        seen_indices.add(raw_index)
        result = {
            "index": raw_index,
            "ok": ok,
            "id": raw_result.get("id"),
            "error": raw_result.get("error"),
        }
        translated.append(_batch_result_with_name(result, names_by_index.get(raw_index)))
    if seen_indices != set(range(requested)):
        raise ToolError(f"{tool_name} did not return one result per submitted item", tool_name=tool_name)
    return translated


async def _prepare_batch_field_items(
    object_type: RecordObjectType,
    items: list[dict[str, Any]],
    *,
    tool_name: str,
) -> tuple[list[dict[str, Any]], dict[int, str | None]]:
    # Batch write approval covers the exact submitted batch, so local validation is fail-fast before mutation.
    valid_items: list[dict[str, Any]] = []
    names_by_index: dict[int, str | None] = {}
    errors: list[str] = []
    for index, fields in enumerate(items):
        name = _record_name_from_fields(fields) if isinstance(fields, dict) else None
        names_by_index[index] = name
        try:
            valid_items.append(await _coerce_write_fields(object_type, fields, tool_name=tool_name))
        except ToolError as exc:
            errors.append(f"items[{index}]: {exc}")
    if errors:
        raise ToolError(
            "; ".join(errors),
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    return valid_items, names_by_index


def _validate_custom_field_type(field_type: str, *, tool_name: str) -> CustomFieldType:
    normalized = _require_unpadded_string(field_type, field_name="field_type", tool_name=tool_name)
    if normalized not in _CUSTOM_FIELD_TYPE_VALUES:
        raise ToolError(
            "field_type must be one of: " + ", ".join(sorted(_CUSTOM_FIELD_TYPE_VALUES)),
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    return cast(CustomFieldType, normalized)


def _build_custom_field_options(
    field_type: CustomFieldType,
    options: list[str] | None,
    *,
    tool_name: str,
) -> dict[str, dict[str, dict[str, list[dict[str, str]]]]] | None:
    if field_type not in _CUSTOM_FIELD_OPTION_TYPES:
        if options is not None:
            raise ToolError(
                "options are only supported for picklist and multi_picklist custom fields",
                tool_name=tool_name,
                is_retryable=False,
                error_type="VALIDATION_ERROR",
            )
        return None
    if not isinstance(options, list) or len(options) == 0:
        raise ToolError(
            "picklist and multi_picklist custom fields require non-empty options",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    custom_options: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, raw_option in enumerate(options):
        option = _require_unpadded_string(raw_option, field_name=f"options[{index}]", tool_name=tool_name)
        if option in seen:
            raise ToolError(
                f"options contains duplicate value `{option}`",
                tool_name=tool_name,
                is_retryable=False,
                error_type="VALIDATION_ERROR",
            )
        seen.add(option)
        custom_options.append({"value": option, "label": option})
    return {"fieldSource": {"customFieldData": {"options": custom_options}}}


# Field mappings for compact record representations.
# Each entry is (output_key, source_key_or_callable).


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="search_records",
    label="Search Records",
    description=(
        "Quick fuzzy-name lookup to resolve names to warehouse record IDs, optionally across multiple object types. "
        "You must specify which object types to search. Use objects=['accounts'] for account lookups, or "
        "objects=['accounts', 'contacts', 'opportunities'] when the type is truly unknown. For filtered, sorted, "
        "or paginated listings of one object type, use list_records. "
        "Returns {records: [{id, display_name, object_type, ...}], count: int, counts_by_object: {type: count}}."
    ),
    tags=["records", "search", "graphql"],
    group="Records",
    icon="table_cells",
    source_type="records",
)
async def search_records(
    query: str,
    objects: list[RecordObjectType],
    rep_ids: list[str] | None = None,
    limit: RecordSearchLimit = 10,
) -> dict[str, Any]:
    """
    Search across warehouse-backed account, opportunity, and contact records.

    Args:
        query: Fuzzy name search string (e.g. "Acme", "John").
        objects: Object types to search. Use plural form: "accounts",
            "contacts", or "opportunities". Use ["accounts"] for account
            lookups, or multiple types when the category is unknown.
        rep_ids: Scope to records owned by these reps.
            Pass ["self"] for the current user.
        limit: Max records to return across all requested object types (1-50).
    """
    tool_name = "search_records"
    normalized_query = _require_non_empty_string(query, field_name="query", tool_name=tool_name)
    normalized_limit = _require_limit(limit, tool_name=tool_name, max_limit=50)
    object_types = _validate_object_types(objects, tool_name=tool_name)
    normalized_rep_ids = _validate_rep_ids(rep_ids, tool_name=tool_name)

    results = await asyncio.gather(
        *[
            _search_object(
                object_type,
                query=normalized_query,
                rep_ids=normalized_rep_ids,
                field_filters=None,
                sort_field=None,
                sort_field_kind=None,
                sort_order=None,
                limit=normalized_limit,
                offset=0,
                tool_name=tool_name,
            )
            for object_type in object_types
        ]
    )

    truncated = _balanced_merge_search_records(results, limit=normalized_limit)

    counts_by_object: dict[str, int] = {}
    for record in truncated:
        obj_type = record.get("object_type", "unknown")
        counts_by_object[obj_type] = counts_by_object.get(obj_type, 0) + 1

    totals_by_object = {
        result["object_type"]: total
        for result in results
        if isinstance(total := result.get("pagination", {}).get("total"), int)
    }

    response: dict[str, Any] = {
        "records": truncated,
        "count": len(truncated),
        "counts_by_object": counts_by_object,
        "totals_by_object": totals_by_object,
        "object_types": object_types,
        "applied_limit": normalized_limit,
    }
    inferred_object_type = _infer_unambiguous_record_object_type(object_types, truncated)
    if inferred_object_type is not None:
        response["object_type"] = inferred_object_type
    return response


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="list_records",
    label="List Records",
    description=(
        "Filter, sort, and paginate warehouse-backed records for one object type. Use search_records first when you "
        "only have a name to resolve. `object_type` is one of: accounts, contacts, opportunities. Returns "
        "{records: [{id, display_name, ...}], total: int, has_more: bool}."
    ),
    tags=["records", "list", "graphql"],
    group="Records",
    icon="table_cells",
    source_type="records",
)
def list_records(
    object_type: RecordObjectType,
    query: str | None = None,
    rep_ids: list[str] | None = None,
    field_filters: list[RecordFieldFilter] | None = None,
    sort_field: str | None = None,
    sort_field_kind: FieldKind | None = None,
    sort_order: SortOrder | None = None,
    limit: RecordPageLimit = 25,
    offset: RecordOffset = 0,
) -> AwaitableToolStream:
    """
    Search or filter records for one object type.

    Args:
        object_type: Record type to query. Use plural form: "accounts",
            "contacts", or "opportunities".
        query: Fuzzy name search string to filter records by display name.
        rep_ids: Scope to records owned by these reps. Pass ["self"] for the current user.
        field_filters: Filter objects. Operators: eq, neq, gt, gte,
            lt, lte, contains, not_contains, starts_with, ends_with,
            in, not_in, between, is, is_not, is_empty, is_not_empty.
            `field` may be a field name, field ID, or `{name, id}` object.
            `value` is required except for is_empty/is_not_empty; `value2`
            is required for between. Set field_kind to "custom" or "metric"
            for non-builtin fields when you already know the kind.
        sort_field: Field name to sort by. Call get_record_fields
            first to discover available field names.
        sort_field_kind: Set to "custom" or "metric" when sorting on
            a non-builtin field. Defaults to builtin if omitted.
        sort_order: Sort direction.
        limit: Max records to return (1-100).
        offset: Pagination offset (0-10000).

    Returns:
        Records, total count, and pagination metadata.
    """
    return AwaitableToolStream(
        lambda: _list_records_stream(
            object_type=object_type,
            query=query,
            rep_ids=rep_ids,
            field_filters=field_filters,
            sort_field=sort_field,
            sort_field_kind=sort_field_kind,
            sort_order=sort_order,
            limit=limit,
            offset=offset,
        )
    )


async def _list_records_stream(
    *,
    object_type: RecordObjectType,
    query: str | None,
    rep_ids: list[str] | None,
    field_filters: list[RecordFieldFilter] | None,
    sort_field: str | None,
    sort_field_kind: FieldKind | None,
    sort_order: SortOrder | None,
    limit: int,
    offset: int,
) -> AsyncIterator[ToolProgress | dict[str, Any]]:
    yield ToolProgress(phase="normalizing", status="Preparing records query")
    normalized_object_type = _validate_object_type(object_type, tool_name="list_records")
    yield ToolProgress(phase="loading", status=f"Loading {normalized_object_type} records")
    result = await _list_records_impl(
        normalized_object_type,
        query=query,
        rep_ids=rep_ids,
        field_filters=field_filters,
        sort_field=sort_field,
        sort_field_kind=sort_field_kind,
        sort_order=sort_order,
        limit=limit,
        offset=offset,
        tool_name="list_records",
    )
    total = result.get("total") if isinstance(result, dict) else None
    yield ToolProgress(phase="complete", status="Records loaded", total=total)
    yield result


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="get_record_fields",
    label="Get Record Fields",
    description=(
        "Load built-in fields, mapped custom columns, and metric fields for a record "
        "object type. Use before filtering or sorting to discover available field names "
        "and IDs. Returns {object_type, built_in_fields: [...], fields: [...], "
        "metric_fields: [...], counts}."
    ),
    tags=["records", "fields", "metadata", "graphql"],
    group="Records",
    icon="list_bullet",
    source_type="records",
)
async def get_record_fields(object_type: RecordObjectType) -> dict[str, Any]:
    """
    Load field metadata before filtering on custom fields or metrics.

    Args:
        object_type: Record type whose field catalog should be loaded.
            Use plural form: "accounts", "contacts", or "opportunities".
    """
    normalized_object_type = _validate_object_type(object_type, tool_name="get_record_fields")
    field_mappings, object_definition = await load_record_metadata(
        normalized_object_type,
        tool_name="get_record_fields",
    )

    compact_fields = [_compact_field_mapping(mapping) for mapping in field_mappings if isinstance(mapping, dict)]
    metric_fields = [field for field in compact_fields if field["is_metric"]]
    mapped_fields = [field for field in compact_fields if not field["is_metric"]]

    return {
        "object_type": normalized_object_type,
        "built_in_fields": [
            _compact_builtin_field(
                field,
                find_field_mapping_or_none(
                    [mapping for mapping in field_mappings if isinstance(mapping, dict)],
                    field_name=str(field.get("name") or ""),
                ),
            )
            for field in object_definition
            if isinstance(field, dict)
        ],
        "fields": mapped_fields,
        "metric_fields": metric_fields,
        "counts": {
            "built_in_fields": len(object_definition),
            "fields": len(mapped_fields),
            "metric_fields": len(metric_fields),
        },
    }


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="get_record",
    label="Get Record",
    description=(
        "Load a warehouse-backed account, opportunity, or contact detail record by ID. "
        "Returns {object_type, record: {id, name, custom_fields, metrics, external_ids, ...}}."
    ),
    tags=["records", "detail", "graphql"],
    group="Records",
    icon="circle_stack",
    source_type="records",
)
async def get_record(
    object_type: RecordObjectType,
    record_id: str,
) -> dict[str, Any]:
    """
    Load one record detail payload by object type and record ID.

    Args:
        object_type: Record type to load. Use plural form: "accounts",
            "contacts", or "opportunities".
        record_id: Warehouse record ID from search_records or list_records.
    """
    normalized_object_type = _validate_object_type(object_type, tool_name="get_record")
    return {
        "object_type": normalized_object_type,
        "record": await _get_record_detail(
            normalized_object_type,
            record_id,
            tool_name="get_record",
        ),
    }


@depends_on_client("graphql")
@tool(
    agent=["RecordsAgent", "MainAgent"],
    name="list_views",
    label="List Views",
    description=(
        "List saved records table views for accounts, opportunities, and contacts. "
        "Optionally filter by object_type. Returns "
        "{views: [{uuid, name, object_type, access_type, ...}], count: int}. "
        "access_type is 'public' or 'private'."
    ),
    tags=["records", "views", "graphql"],
    group="Records",
    icon="queue_list",
    source_type="records",
)
async def list_views(
    object_type: RecordObjectType | None = None,
) -> dict[str, Any]:
    """
    List saved records views and return compact view summaries.

    Args:
        object_type: Optional record type filter. Use plural form:
            "accounts", "contacts", or "opportunities". Omit to list
            views across all record types.
    """
    normalized_object_type: RecordObjectType | None = None
    if object_type is not None:
        normalized_object_type = _validate_object_type(object_type, tool_name="list_views")

    response = await execute_graphql(
        "ListViews",
        LIST_VIEWS_QUERY,
        {},
        tool_name="list_views",
    )
    payload = extract_graphql_payload(response, "views", tool_name="list_views")
    if not isinstance(payload, list):
        raise ToolError("Expected views to return a list", tool_name="list_views")

    views: list[dict[str, Any]] = []
    for raw_view in payload:
        if not isinstance(raw_view, dict):
            continue
        view_object_type = _record_object_type_or_none(raw_view.get("type"))
        if view_object_type is None:
            continue
        if normalized_object_type is not None and view_object_type != normalized_object_type:
            continue

        view_filters = raw_view.get("filters")
        columns = _extract_view_columns(view_filters)
        filters = _extract_view_filters(view_filters)
        views.append(
            {
                "uuid": raw_view.get("uuid"),
                "name": raw_view.get("name"),
                "object_type": view_object_type,
                "access_type": raw_view.get("accessType"),
                "column_count": len(columns),
                "filter_count": len(filters),
            }
        )

    return {"views": views, "count": len(views)}


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="get_view",
    label="Get View",
    description=(
        "Load one saved records table view by UUID. Returns "
        "{view: {uuid, name, columns, filters, sorting, list_records_input}} "
        "-- list_records_input is safe to pass to list_records; grouped/OR filters are returned as filter_logic."
    ),
    tags=["records", "views", "graphql"],
    group="Records",
    icon="eye",
    source_type="records",
)
async def get_view(view_uuid: str) -> dict[str, Any]:
    """
    Load one saved records view by UUID.

    Args:
        view_uuid: Saved view UUID from list_views.
    """
    normalized_view_uuid = _require_unpadded_string(view_uuid, field_name="view_uuid", tool_name="get_view")
    response = await execute_graphql(
        "GetView",
        GET_VIEW_QUERY,
        {"uuid": normalized_view_uuid},
        tool_name="get_view",
    )
    payload = extract_graphql_payload(response, "view", tool_name="get_view")
    if payload is None:
        raise ToolError(
            f"No view found for view_uuid `{normalized_view_uuid}`",
            tool_name="get_view",
        )
    if not isinstance(payload, dict):
        raise ToolError("Expected view to return an object", tool_name="get_view")

    object_type = _record_object_type_or_none(payload.get("type"))
    if object_type is None:
        raise ToolError(
            f"View `{normalized_view_uuid}` is not a records table view",
            tool_name="get_view",
        )

    view_filters = payload.get("filters")
    columns = _extract_view_columns(view_filters)
    active_filters = _extract_view_filters(view_filters)
    filter_logic = _build_view_filter_logic(view_filters)
    list_records_input, unsupported_filters = _build_view_list_records_input(
        object_type,
        view_filters,
    )

    view_data: dict[str, Any] = {
        "uuid": payload.get("uuid"),
        "name": payload.get("name"),
        "object_type": object_type,
        "access_type": payload.get("accessType"),
        "locked": payload.get("locked"),
        "created_at": payload.get("createdAt"),
        "updated_at": payload.get("updatedAt"),
        "columns": columns,
        "column_count": len(columns),
        "filter_count": len(active_filters),
        "filter_summaries": [
            summary
            for summary in (_summarize_view_filter(filter_config) for filter_config in active_filters)
            if summary is not None
        ],
        "sorting": view_filters.get("sorting") if isinstance(view_filters, dict) else None,
        "list_records_input": list_records_input,
    }
    if filter_logic is not None and _view_filters_have_grouped_or_logic(view_filters):
        view_data["filter_logic"] = filter_logic
    if unsupported_filters:
        view_data["unsupported_filters"] = unsupported_filters

    return {"view": view_data}


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="record_metric_drilldown",
    label="Metric Drilldown",
    description=(
        "Expand a warehouse metric field into its underlying meetings or email threads. "
        "Returns {field: {id, name, label}, meetings: [...], email_threads: [...], total: int}."
    ),
    tags=["records", "metrics", "graphql"],
    group="Records",
    icon="magnifying_glass",
    source_type="records",
)
async def record_metric_drilldown(
    object_type: RecordObjectType,
    record_id: str,
    field_id: str,
    limit: RecordPageLimit = 20,
    offset: RecordOffset = 0,
    thread_id: str | None = None,
    meeting_uuid: str | None = None,
) -> dict[str, Any]:
    """
    Expand a metric field into underlying meeting or email evidence.

    Args:
        object_type: Record type. Use plural form: "accounts", "contacts",
            or "opportunities".
        record_id: Record to drill down on.
        field_id: Metric field ID to expand. Use the `id` value from get_record_fields.
        limit: Max evidence items to return (1-100).
        offset: Pagination offset (0-10000).
        thread_id: Narrow results to a specific email thread.
        meeting_uuid: Narrow results to a specific meeting.
    """
    normalized_object_type = _validate_object_type(object_type, tool_name="record_metric_drilldown")
    normalized_record_id = _require_unpadded_string(
        record_id, field_name="record_id", tool_name="record_metric_drilldown"
    )
    normalized_limit = _require_limit(limit, tool_name="record_metric_drilldown", max_limit=100)
    normalized_offset = _require_offset(offset, tool_name="record_metric_drilldown")

    field_mappings, _ = await load_record_metadata(
        normalized_object_type,
        tool_name="record_metric_drilldown",
    )
    mapping = _find_field_mapping(
        [mapping for mapping in field_mappings if isinstance(mapping, dict)],
        field_id=field_id,
        tool_name="record_metric_drilldown",
    )
    if not _is_metric_mapping(mapping):
        raise ToolError(
            "record_metric_drilldown only supports metric fields",
            tool_name="record_metric_drilldown",
        )

    resolved_field_id = int(str(mapping.get("id")))
    drilldown_input: dict[str, Any] = {
        "fieldId": resolved_field_id,
        "entityId": normalized_record_id,
        "entityType": normalized_object_type,
        "limit": normalized_limit,
        "offset": normalized_offset,
    }
    if mapping.get("aggregateChildren") is True:
        drilldown_input["aggregateChildren"] = True
    if thread_id is not None:
        drilldown_input["threadId"] = _require_unpadded_string(
            thread_id, field_name="thread_id", tool_name="record_metric_drilldown"
        )
    if meeting_uuid is not None:
        drilldown_input["meetingUuid"] = _require_unpadded_string(
            meeting_uuid,
            field_name="meeting_uuid",
            tool_name="record_metric_drilldown",
        )

    response = await execute_graphql(
        "MetricDrilldown",
        METRIC_DRILLDOWN_QUERY,
        {"input": drilldown_input},
        tool_name="record_metric_drilldown",
    )
    payload = extract_graphql_payload(
        response,
        "metricDrilldown",
        tool_name="record_metric_drilldown",
    )
    if not isinstance(payload, dict):
        raise ToolError(
            "Expected metricDrilldown to be an object",
            tool_name="record_metric_drilldown",
        )

    return {
        "field": {
            "id": mapping.get("id"),
            "name": mapping.get("name"),
            "label": mapping.get("label"),
        },
        "config": payload.get("config"),
        "meetings": payload.get("meetings"),
        "email_threads": payload.get("emailThreads"),
        "total": payload.get("total"),
        "pagination": payload.get("pagination"),
        "applied_limit": normalized_limit,
        "applied_offset": normalized_offset,
    }


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="update_record_field",
    label="Update Record Field",
    description=(
        "Update a supported account, opportunity, or contact field. "
        "Returns {success, field: {id, name, label}, value}. Readonly fields cannot be updated."
    ),
    tags=["records", "write", "graphql"],
    group="Records",
    icon="pencil_square",
    source_type="records",
    require_approval=True,
)
async def update_record_field(
    object_type: RecordObjectType,
    record_id: str,
    value: str | int | float | bool | list[str] | None,
    field_id: str,
) -> dict[str, Any]:
    """
    Update a mapped field by field_id.

    Args:
        object_type: Record type. Use plural form: "accounts", "contacts",
            or "opportunities".
        record_id: Record to update.
        value: New field value. Pass None to explicitly clear the field.
        field_id: Field to update by ID. Use the `id` value from get_record_fields.
    """
    normalized_object_type = _validate_object_type(object_type, tool_name="update_record_field")
    normalized_record_id = _require_unpadded_string(record_id, field_name="record_id", tool_name="update_record_field")

    field_mappings, _ = await load_record_metadata(
        normalized_object_type,
        tool_name="update_record_field",
    )
    field_reference = _resolve_upsert_field_reference(
        [mapping for mapping in field_mappings if isinstance(mapping, dict)],
        field_id=field_id,
        tool_name="update_record_field",
    )
    coerced_fields = await _coerce_write_fields(
        normalized_object_type,
        {str(field_reference.get("name")): value},
        tool_name="update_record_field",
    )
    normalized_value = coerced_fields[str(field_reference.get("name"))]

    response = await execute_graphql(
        "UpsertFieldObjectValue",
        UPSERT_FIELD_OBJECT_VALUE_MUTATION,
        {
            "input": {
                "fieldUuid": str(field_reference.get("field_uuid")),
                "objectType": normalized_object_type,
                "objectUuid": normalized_record_id,
                "value": normalized_value,
            }
        },
        tool_name="update_record_field",
    )
    payload = extract_graphql_payload(
        response,
        "upsertFieldObjectValue",
        tool_name="update_record_field",
    )
    if not isinstance(payload, dict) or not payload.get("success"):
        raise ToolError(
            f"Failed to update field `{field_reference.get('name')}`",
            tool_name="update_record_field",
        )

    outbox = payload.get("outbox")
    writeback = (
        {"status": "skipped", "target_crms": [], "ids": []}
        if outbox is None
        else writeback_from_outbox(outbox, tool_name="update_record_field")
    )

    return {
        "success": True,
        "object_type": normalized_object_type,
        "record_id": normalized_record_id,
        "field": {
            "id": field_reference.get("field_uuid"),
            "name": field_reference.get("name"),
            "label": field_reference.get("label"),
        },
        "value": normalized_value,
        "writeback": writeback,
    }


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="update_account_owner",
    label="Update Account Owner",
    description="Assign an account owner through the GraphQL warehouse-backed mutation.",
    tags=["records", "accounts", "write", "graphql"],
    group="Records",
    icon="user_circle",
    source_type="records",
    require_approval=True,
)
async def update_account_owner(account_id: str, owner_user_id: str) -> dict[str, Any]:
    """
    Update an account owner.

    Args:
        account_id: Account ID from search_records, list_records, or get_record.
        owner_user_id: Syncly userId. Use resolve_users first when starting from a name or email.
    """
    normalized_account_id = _require_unpadded_string(
        account_id, field_name="account_id", tool_name="update_account_owner"
    )
    normalized_owner_user_id = _require_unpadded_string(
        owner_user_id,
        field_name="owner_user_id",
        tool_name="update_account_owner",
    )
    response = await execute_graphql(
        "UpdateAccountOwner",
        UPDATE_ACCOUNT_OWNER_MUTATION,
        {
            "input": {
                "accountId": normalized_account_id,
                "ownerUserId": normalized_owner_user_id,
            }
        },
        tool_name="update_account_owner",
    )
    payload = extract_graphql_payload(
        response,
        "updateAccountOwner",
        tool_name="update_account_owner",
    )
    if payload is not True:
        raise ToolError(
            "Failed to update account owner",
            tool_name="update_account_owner",
        )

    return {
        "success": True,
        "account_id": normalized_account_id,
        "owner_user_id": normalized_owner_user_id,
    }


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="update_contact_account",
    label="Update Contact Account",
    description="Set or clear the account linked to a contact.",
    tags=["records", "contacts", "write", "graphql"],
    group="Records",
    icon="link",
    source_type="records",
    require_approval=True,
)
async def update_contact_account(
    contact_id: str,
    account_id: str | None = None,
) -> dict[str, Any]:
    """
    Update the account assignment for a contact.

    Args:
        contact_id: Contact ID from search_records, list_records, or get_record.
        account_id: Account ID to link. Omit only when intentionally clearing the contact's account.
    """
    normalized_contact_id = _require_unpadded_string(
        contact_id, field_name="contact_id", tool_name="update_contact_account"
    )
    normalized_account_id: str | None = None
    if account_id is not None:
        normalized_account_id = _require_unpadded_string(
            account_id,
            field_name="account_id",
            tool_name="update_contact_account",
        )

    response = await execute_graphql(
        "UpdateContactAccount",
        UPDATE_CONTACT_ACCOUNT_MUTATION,
        {
            "input": {
                "contactId": normalized_contact_id,
                "accountId": normalized_account_id,
            }
        },
        tool_name="update_contact_account",
    )
    payload = extract_graphql_payload(
        response,
        "updateContactAccount",
        tool_name="update_contact_account",
    )
    if not isinstance(payload, dict):
        raise ToolError(
            "Failed to update contact account",
            tool_name="update_contact_account",
        )

    return {
        "success": True,
        "contact_id": payload.get("contactId"),
        "account_id": payload.get("accountId"),
        "updated_at": payload.get("updatedAt"),
    }


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="create_record",
    label="Create Record",
    description=(
        "Create a canonical Syncly record (accounts, contacts, or opportunities). Writes to Syncly's "
        "warehouse-backed store, makes the record visible across the app immediately, and syncs to connected CRMs "
        "asynchronously. Create fields must be exact field-registry names; only values intended to persist on the "
        "record belong in fields. Returns {success: bool, "
        "record: <raw canonical row with camelCase columns>, record_id: str, writeback: "
        "{status: 'pending'|'skipped', target_crms: [str], ids: [str]}}."
    ),
    tags=["records", "write", "graphql"],
    group="Records",
    icon="plus_circle",
    source_type="records",
    require_approval=True,
)
async def create_record(object_type: RecordObjectType, fields: RecordFields) -> dict[str, Any]:
    """
    Create a new account, contact, or opportunity in Syncly.

    Args:
        object_type: Plural canonical object type: accounts, contacts, or opportunities.
        fields: Field name -> value map for stored CRM fields only. Use known built-in names, or call
            get_record_fields to discover valid custom names, required fields, and picklist options before creating.
            Common built-ins include accountName/website for accounts, firstName/lastName/email for contacts, and
            opportunityName/stageName/amount/closeDate for opportunities. Do not include non-field prose unless
            get_record_fields returns an exact field for it.
    """
    tool_name = "create_record"
    normalized_object_type = _validate_object_type(object_type, tool_name=tool_name)
    coerced = await _coerce_write_fields(normalized_object_type, fields, tool_name=tool_name)
    response = await execute_graphql(
        "CreateRecord",
        CREATE_RECORD_MUTATION,
        {"input": {"objectType": normalized_object_type, "fields": coerced}},
        tool_name=tool_name,
    )
    return _record_write_result(response, "createRecord", tool_name=tool_name)


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="update_record",
    label="Update Record",
    description=(
        "Update multiple fields on one canonical Syncly account, contact, or opportunity. Writes to Syncly's "
        "warehouse-backed store, makes changes visible across the app immediately, and syncs to connected CRMs "
        "asynchronously. Update fields must be exact field-registry names; only values intended to persist on the "
        "record belong in fields. Returns {success: bool, record: <raw canonical row with camelCase columns>, "
        "record_id: str, writeback: {status: 'pending'|'skipped', target_crms: [str], ids: [str]}}."
    ),
    tags=["records", "write", "graphql"],
    group="Records",
    icon="pencil_square",
    source_type="records",
    require_approval=True,
)
async def update_record(object_type: RecordObjectType, record_id: str, fields: RecordFields) -> dict[str, Any]:
    """
    Update fields on one account, contact, or opportunity in Syncly.

    Args:
        object_type: Plural canonical object type: accounts, contacts, or opportunities.
        record_id: Record ID from search_records, list_records, or get_record.
        fields: Field name -> value map for stored CRM fields only. Use known built-in names, or call
            get_record_fields to discover valid custom names and picklist options. Common built-ins include
            accountName/website for accounts, firstName/lastName/email for contacts, and
            opportunityName/stageName/amount/closeDate for opportunities. Do not include non-field prose unless
            get_record_fields returns an exact field for it.
    """
    tool_name = "update_record"
    normalized_object_type = _validate_object_type(object_type, tool_name=tool_name)
    normalized_record_id = _require_unpadded_string(record_id, field_name="record_id", tool_name=tool_name)
    coerced = await _coerce_write_fields(normalized_object_type, fields, tool_name=tool_name)
    response = await execute_graphql(
        "UpdateRecord",
        UPDATE_RECORD_MUTATION,
        {"input": {"objectType": normalized_object_type, "recordId": normalized_record_id, "fields": coerced}},
        tool_name=tool_name,
    )
    return _record_write_result(response, "updateRecord", tool_name=tool_name)


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="delete_record",
    label="Delete Record",
    description=(
        "Soft-delete one canonical Syncly account, contact, or opportunity after the user has named the specific "
        "record. The Syncly delete is recoverable by an admin; linked CRMs are archived/deleted asynchronously. "
        "Returns {success: bool, object_type: str, record_id: str, writeback: {status: 'pending'|'skipped', "
        "target_crms: [str], ids: [str]}}."
    ),
    tags=["records", "write", "graphql"],
    group="Records",
    icon="trash",
    source_type="records",
    require_approval=True,
)
async def delete_record(object_type: RecordObjectType, record_id: str) -> dict[str, Any]:
    """
    Delete one account, contact, or opportunity in Syncly.

    Args:
        object_type: Plural canonical object type: accounts, contacts, or opportunities.
        record_id: Record ID from search_records, list_records, or get_record. Restate the record name
            to the user before calling this tool.
    """
    tool_name = "delete_record"
    normalized_object_type = _validate_object_type(object_type, tool_name=tool_name)
    normalized_record_id = _require_unpadded_string(record_id, field_name="record_id", tool_name=tool_name)
    response = await execute_graphql(
        "DeleteRecord",
        DELETE_RECORD_MUTATION,
        {"input": {"objectType": normalized_object_type, "recordId": normalized_record_id}},
        tool_name=tool_name,
    )
    return _record_write_result(response, "deleteRecord", tool_name=tool_name, include_record=False)


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="batch_create_records",
    label="Batch Create Records",
    description=(
        "Create up to 200 records in one approved operation. Each field map uses exact field-registry names; local "
        "validation is fail-fast before any mutation. Server-side results are cached. The LLM-visible result is "
        "{cache_id, tool_name, summary: {title, subtitle}}. Display details by emitting "
        '<crm_batch_result ref="CACHE_ID"/> on its own line.'
    ),
    tags=["records", "write", "graphql", "batch"],
    group="Records",
    icon="plus_circle",
    source_type="records",
    require_approval=True,
)
async def batch_create_records(object_type: RecordObjectType, records: BatchCreateItems) -> dict[str, Any]:
    """
    Create records in one batch.

    Args:
        object_type: Plural canonical object type: accounts, contacts, or opportunities.
        records: One exact field-name map per record. Include real name fields such as accountName, firstName/lastName,
            or opportunityName when available.
    """
    tool_name = "batch_create_records"
    normalized_object_type = _validate_object_type(object_type, tool_name=tool_name)
    _require_batch_items_count(records, field_name="records", tool_name=tool_name)
    valid_records, names_by_index = await _prepare_batch_field_items(
        normalized_object_type,
        records,
        tool_name=tool_name,
    )

    response = await execute_graphql(
        "BatchCreateRecords",
        BATCH_CREATE_RECORDS_MUTATION,
        {"input": {"objectType": normalized_object_type, "records": valid_records}},
        tool_name=tool_name,
    )
    payload = _require_record_write_payload(
        extract_graphql_payload(response, "batchCreateRecords", tool_name=tool_name),
        tool_name=tool_name,
    )
    remote_results = _translate_batch_results(
        payload.get("results"),
        names_by_index=names_by_index,
        requested=len(records),
        tool_name=tool_name,
    )

    results = sorted(remote_results, key=lambda result: result["index"])
    summary = _batch_summary(len(records), payload, tool_name=tool_name)
    return {
        "success": summary["failed"] == 0,
        "object_type": normalized_object_type,
        "operation": "create",
        "summary": summary,
        "results": results,
    }


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="batch_update_records",
    label="Batch Update Records",
    description=(
        "Update fields on up to 200 records in one approved operation. Each field map uses exact field-registry "
        "names; local validation is fail-fast before any mutation. Server-side results are cached. The LLM-visible "
        "result is {cache_id, tool_name, summary: {title, subtitle}}. Display details by emitting "
        '<crm_batch_result ref="CACHE_ID"/> on its own line.'
    ),
    tags=["records", "write", "graphql", "batch"],
    group="Records",
    icon="pencil_square",
    source_type="records",
    require_approval=True,
)
async def batch_update_records(object_type: RecordObjectType, updates: BatchUpdateItems) -> dict[str, Any]:
    """
    Update records in one batch.

    Args:
        object_type: Plural canonical object type: accounts, contacts, or opportunities.
        updates: One record_id plus exact field-name map per record.
    """
    tool_name = "batch_update_records"
    normalized_object_type = _validate_object_type(object_type, tool_name=tool_name)
    _require_batch_items_count(updates, field_name="updates", tool_name=tool_name)

    valid_updates: list[dict[str, Any]] = []
    names_by_index: dict[int, str | None] = {}
    errors: list[str] = []
    for index, update in enumerate(updates):
        if isinstance(update, BatchRecordUpdate):
            raw_record_id = update.record_id
            fields = update.fields
        elif isinstance(update, dict):
            raw_record_id = update.get("record_id")
            fields = update.get("fields")
        else:
            errors.append(f"updates[{index}]: updates[] must be an object")
            continue
        names_by_index[index] = _record_name_from_fields(fields) if isinstance(fields, dict) else None
        try:
            record_id = _require_unpadded_string(raw_record_id, field_name="updates[].record_id", tool_name=tool_name)
            coerced = await _coerce_write_fields(normalized_object_type, fields, tool_name=tool_name)
            valid_updates.append({"recordId": record_id, "fields": coerced})
        except ToolError as exc:
            errors.append(f"updates[{index}]: {exc}")
    if errors:
        raise ToolError(
            "; ".join(errors),
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    response = await execute_graphql(
        "BatchUpdateRecords",
        BATCH_UPDATE_RECORDS_MUTATION,
        {"input": {"objectType": normalized_object_type, "updates": valid_updates}},
        tool_name=tool_name,
    )
    payload = _require_record_write_payload(
        extract_graphql_payload(response, "batchUpdateRecords", tool_name=tool_name),
        tool_name=tool_name,
    )
    remote_results = _translate_batch_results(
        payload.get("results"),
        names_by_index=names_by_index,
        requested=len(updates),
        tool_name=tool_name,
    )

    results = sorted(remote_results, key=lambda result: result["index"])
    summary = _batch_summary(len(updates), payload, tool_name=tool_name)
    return {
        "success": summary["failed"] == 0,
        "object_type": normalized_object_type,
        "operation": "update",
        "summary": summary,
        "results": results,
    }


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="batch_delete_records",
    label="Batch Delete Records",
    description=(
        "Soft-delete up to 200 records in one approved operation. Local validation is fail-fast before any mutation; "
        "server-side results are cached. The LLM-visible result is {cache_id, tool_name, summary: {title, subtitle}}. "
        'Display details by emitting <crm_batch_result ref="CACHE_ID"/> on its own line.'
    ),
    tags=["records", "write", "graphql", "batch"],
    group="Records",
    icon="trash",
    source_type="records",
    require_approval=True,
)
async def batch_delete_records(object_type: RecordObjectType, record_ids: BatchRecordIds) -> dict[str, Any]:
    """
    Delete records in one batch.

    Args:
        object_type: Plural canonical object type: accounts, contacts, or opportunities.
        record_ids: Record IDs to delete. Order children before parents when both appear in the same batch.
    """
    tool_name = "batch_delete_records"
    normalized_object_type = _validate_object_type(object_type, tool_name=tool_name)
    _require_batch_items_count(record_ids, field_name="record_ids", tool_name=tool_name)

    valid_record_ids: list[str] = []
    errors: list[str] = []
    names_by_index: dict[int, str | None] = {}
    for index, record_id in enumerate(record_ids):
        try:
            valid_record_ids.append(_require_unpadded_string(record_id, field_name="record_ids[]", tool_name=tool_name))
        except ToolError as exc:
            errors.append(f"record_ids[{index}]: {exc}")
    if errors:
        raise ToolError(
            "; ".join(errors),
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    response = await execute_graphql(
        "BatchDeleteRecords",
        BATCH_DELETE_RECORDS_MUTATION,
        {"input": {"objectType": normalized_object_type, "recordIds": valid_record_ids}},
        tool_name=tool_name,
    )
    payload = _require_record_write_payload(
        extract_graphql_payload(response, "batchDeleteRecords", tool_name=tool_name),
        tool_name=tool_name,
    )
    remote_results = _translate_batch_results(
        payload.get("results"),
        names_by_index=names_by_index,
        requested=len(record_ids),
        tool_name=tool_name,
    )

    results = sorted(remote_results, key=lambda result: result["index"])
    summary = _batch_summary(len(record_ids), payload, tool_name=tool_name)
    return {
        "success": summary["failed"] == 0,
        "object_type": normalized_object_type,
        "operation": "delete",
        "summary": summary,
        "results": results,
    }


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="create_custom_field",
    label="Create Custom Field",
    description=(
        "Create a new Syncly custom field on accounts, contacts, or opportunities. Supported field_type values are "
        "text, number, boolean, date, picklist, and multi_picklist; picklist/multi_picklist require options. "
        "Returns {success: bool, field: {id, name, label, type, object_type, options, snowflake_synced}}."
    ),
    tags=["records", "write", "graphql", "fields"],
    group="Records",
    icon="table_cells",
    source_type="records",
    require_approval=True,
)
async def create_custom_field(
    object_type: RecordObjectType,
    label: str,
    field_type: CustomFieldType,
    description: str | None = None,
    options: list[str] | None = None,
) -> dict[str, Any]:
    """
    Create a Syncly custom field definition.

    Args:
        object_type: Plural object type the field attaches to.
        label: Human-facing label, e.g. "Migration Tier". The API owns final field metadata.
        field_type: API-supported field data type. picklist/multi_picklist require options.
        description: Optional help text shown in the app.
        options: Option labels, in display order. Required for picklist/multi_picklist types.
    """
    tool_name = "create_custom_field"
    normalized_object_type = _validate_object_type(object_type, tool_name=tool_name)
    normalized_label = _require_unpadded_string(label, field_name="label", tool_name=tool_name)
    normalized_field_type = _validate_custom_field_type(field_type, tool_name=tool_name)
    normalized_description = None
    if description is not None:
        normalized_description = _require_unpadded_string(description, field_name="description", tool_name=tool_name)
    field_options_payload = _build_custom_field_options(normalized_field_type, options, tool_name=tool_name)

    field_mappings, object_definition = await load_record_metadata(
        normalized_object_type,
        tool_name=tool_name,
    )
    label_key = normalized_label.casefold()
    for field in [*field_mappings, *object_definition]:
        if not isinstance(field, dict):
            continue
        existing_label = field.get("label")
        existing_name = field.get("name")
        if (
            isinstance(existing_label, str)
            and existing_label.casefold() == label_key
            or isinstance(existing_name, str)
            and existing_name.casefold() == label_key
        ):
            raise ToolError(
                f"Field `{normalized_label}` already exists as `{existing_name or existing_label}`",
                tool_name=tool_name,
                is_retryable=False,
                error_type="VALIDATION_ERROR",
            )

    input_payload: dict[str, Any] = {
        "name": normalized_label,
        "label": normalized_label,
        "type": _API_CUSTOM_FIELD_TYPE[normalized_field_type],
        "targetTableName": normalized_object_type,
    }
    if normalized_description is not None:
        input_payload["description"] = normalized_description
    if field_options_payload is not None:
        input_payload["options"] = field_options_payload

    response = await execute_graphql(
        "CreateCustomField",
        CREATE_CUSTOM_FIELD_MUTATION,
        {"input": input_payload},
        tool_name=tool_name,
    )
    field = extract_graphql_payload(response, "createCustomField", tool_name=tool_name)
    if not isinstance(field, dict):
        raise ToolError("Expected createCustomField to return a field", tool_name=tool_name)
    field_options = field.get("fieldOptions")
    target_table_name = _require_response_string(field, "targetTableName", tool_name=tool_name)
    return {
        "success": True,
        "field": {
            "id": field.get("id"),
            "name": field.get("name"),
            "label": field.get("label"),
            "type": field.get("type"),
            "object_type": target_table_name,
            "options": field_options if isinstance(field_options, list) else [],
            "snowflake_column_name": field.get("snowflakeColumnName"),
            "snowflake_synced": field.get("snowflakeSynced"),
        },
    }


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="describe_picklist",
    label="Describe Picklist",
    description="Get active picklist/dropdown values for a specific field by name.",
    tags=["records", "fields", "picklist", "graphql"],
    group="Records",
    icon="list_bullet",
    source_type="records",
)
async def describe_picklist(
    field_name: str,
    object_type: RecordObjectType,
) -> dict[str, Any]:
    """
    Get active picklist values for a field by name.

    Args:
        field_name: The field name.
        object_type: The object type. Use plural form: "accounts",
            "contacts", or "opportunities".
    """
    normalized_field_name = _require_non_empty_string(
        field_name, field_name="field_name", tool_name="describe_picklist"
    )
    normalized_object_type = _validate_object_type(object_type, tool_name="describe_picklist")
    response = await execute_graphql(
        "FieldByName",
        FIELD_BY_NAME_QUERY,
        {"name": normalized_field_name, "objectType": normalized_object_type},
        tool_name="describe_picklist",
    )
    field = extract_graphql_payload(response, "fieldByName", tool_name="describe_picklist")
    if field is None:
        raise ToolError(
            f"Field '{normalized_field_name}' not found on {normalized_object_type}",
            tool_name="describe_picklist",
        )

    options = field.get("fieldOptions") or []
    return {
        "object_type": normalized_object_type,
        "field": field.get("name"),
        "label": field.get("label"),
        "type": field.get("type"),
        "values": [
            {
                "label": o.get("label"),
                "value": o.get("value"),
            }
            for o in options
            if isinstance(o, dict)
        ],
    }


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="list_custom_object_schemas",
    label="List Custom Object Schemas",
    description=(
        "Discover custom object schemas that can be queried with search_custom_objects. "
        "Returns schema UUIDs, slugs, upload types, fields, and child schemas."
    ),
    tags=["records", "entities", "custom", "schema", "graphql"],
    group="Records",
    icon="list_bullet",
    source_type="records",
)
async def list_custom_object_schemas(
    parent_schema_uuid: str | None = None,
    include_fields: bool = True,
) -> dict[str, Any]:
    """
    List custom/zero-copy object schemas and their queryable fields.

    Args:
        parent_schema_uuid: Optional parent schema UUID for discovering child custom object schemas.
        include_fields: Whether to include queryable field ids and labels in each schema summary.
    """
    if not isinstance(include_fields, bool):
        raise ToolError("include_fields must be a boolean", tool_name="list_custom_object_schemas")

    normalized_parent_schema_uuid = None
    if parent_schema_uuid is not None:
        normalized_parent_schema_uuid = _require_non_empty_string(
            parent_schema_uuid,
            field_name="parent_schema_uuid",
            tool_name="list_custom_object_schemas",
        )
    schemas = await _load_custom_object_schemas(
        parent_schema_uuid=normalized_parent_schema_uuid,
        tool_name="list_custom_object_schemas",
    )
    return {
        "schemas": [
            _compact_custom_object_schema(schema, include_fields=include_fields)
            for schema in schemas
            if isinstance(schema, dict)
        ],
        "count": len(schemas),
    }


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="search_custom_objects",
    label="Search Custom Objects",
    description=(
        "Search custom entity data such as Intercom conversations, Hotglue objects, "
        "or any zero-copy entity uploads. Use entity_uuid from list_custom_object_schemas, "
        "or pass schema_slug for a friendlier lookup."
    ),
    tags=["records", "entities", "custom", "graphql"],
    group="Records",
    icon="table_cells",
    source_type="records",
)
async def search_custom_objects(
    entity_uuid: str | None = None,
    schema_slug: str | None = None,
    account_id: str | None = None,
    parent_id: str | None = None,
    filters: CustomObjectFilterNode | None = None,
    sorting: CustomObjectSorting | None = None,
    fields: list[str] | None = None,
    include_schema: bool = False,
    offset: RecordOffset = 0,
    limit: RecordPageLimit = 20,
) -> dict[str, Any]:
    """
    Query custom/zero-copy entity data (Intercom conversations, Hotglue objects, etc.).

    Args:
        entity_uuid: The entity schema UUID (identifies which custom object type to query).
        schema_slug: Optional schema slug/name lookup when the UUID is not handy.
        account_id: Optional account ID to scope results to a specific account.
        parent_id: Optional parent record ID for child entity lookups.
        filters: Structured filter node. Use field/operator/value leaves and optional nested filters with join.
            Field ids come from list_custom_object_schemas. Use the same canonical operators as list_records.
            Raw Elasticsearch DSL and non-canonical operator spellings are not accepted.
        sorting: Optional sorting specification {"field": "...", "order": "asc" | "desc"}.
        fields: Optional list of data field IDs to return in each record.
        include_schema: Include compact schema metadata in the response.
        offset: Pagination offset (0-10000).
        limit: Max results (1-100).
    """
    schema = await _resolve_custom_object_schema(
        entity_uuid=entity_uuid,
        schema_slug=schema_slug,
        tool_name="search_custom_objects",
    )
    normalized_entity_uuid = _require_non_empty_string(
        schema.get("uuid"),
        field_name="schema.uuid",
        tool_name="search_custom_objects",
    )
    normalized_limit = _require_limit(limit, tool_name="search_custom_objects", max_limit=100)
    normalized_offset = _require_offset(offset, tool_name="search_custom_objects")
    projection_fields = _validate_custom_object_projection(fields, schema, tool_name="search_custom_objects")
    normalized_filters = _build_custom_object_filters(filters, schema, tool_name="search_custom_objects")
    normalized_sorting = _build_custom_object_sorting(sorting, schema, tool_name="search_custom_objects")

    variables: dict[str, Any] = {
        "entityUuid": normalized_entity_uuid,
        "offset": normalized_offset,
        "limit": normalized_limit,
    }
    if account_id is not None:
        variables["accountId"] = _require_non_empty_string(
            account_id, field_name="account_id", tool_name="search_custom_objects"
        )
    if parent_id is not None:
        variables["parentId"] = _require_non_empty_string(
            parent_id, field_name="parent_id", tool_name="search_custom_objects"
        )
    if normalized_filters is not None:
        variables["filters"] = normalized_filters
    if normalized_sorting is not None:
        variables["sorting"] = normalized_sorting

    response = await execute_graphql(
        "EntityUploads",
        ENTITY_UPLOADS_QUERY,
        {"input": variables},
        tool_name="search_custom_objects",
    )
    payload = extract_graphql_payload(response, "entityUploads", tool_name="search_custom_objects")
    if not isinstance(payload, dict):
        raise ToolError("Expected entityUploads to return an object", tool_name="search_custom_objects")

    records = payload.get("data")
    if not isinstance(records, list):
        raise ToolError("Expected entityUploads.data to be a list", tool_name="search_custom_objects")
    pagination = payload.get("pagination")
    if not isinstance(pagination, dict):
        raise ToolError("Expected entityUploads.pagination to be an object", tool_name="search_custom_objects")

    schema_result = (
        _compact_custom_object_schema(schema, include_fields=True)
        if include_schema
        else {
            "uuid": schema.get("uuid"),
            "name": schema.get("name"),
            "slug": schema.get("slug"),
            "upload_type": schema.get("uploadType"),
        }
    )
    result: dict[str, Any] = {
        "schema": schema_result,
        "records": [
            _project_custom_object_record(record, projection_fields) for record in records if isinstance(record, dict)
        ],
        "total": pagination.get("total", 0),
        "offset": pagination.get("offset", normalized_offset),
        "limit": pagination.get("limit", normalized_limit),
        "status": payload.get("status"),
    }
    if projection_fields is not None:
        result["fields"] = projection_fields
    return result
