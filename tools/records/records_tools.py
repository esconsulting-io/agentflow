"""
Warehouse-backed records tools for RecordsAgent.

These tools use the API GraphQL layer so request Auth0 context flows through the
shared GraphQL client just like meetings and emails.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import logging
from typing import Any, Literal

from config.settings import MAIN_AGENT_NAME
from framework.base_client import depends_on_client
from framework.context.tool_context import ensure_request_cache
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.tools.progress import ToolProgress
from framework.tools.streaming import AwaitableToolStream
from framework.utils.graphql_helper import execute_graphql, extract_graphql_payload

RECORDS_AGENT_NAME = "RecordsAgent"

RecordObjectType = Literal["accounts", "opportunities", "contacts"]
RecordObjectTypeInput = Literal[
    "account",
    "accounts",
    "opportunity",
    "opportunities",
    "contact",
    "contacts",
]
FieldKind = Literal["builtin", "custom", "metric"]
SortOrder = Literal["asc", "desc"]
RecordMetadata = tuple[list[dict[str, Any]], list[dict[str, Any]]]

logger = logging.getLogger(__name__)

SEARCH_SYNCLY_ACCOUNTS_QUERY = """
query SearchSynclyAccounts($input: SynclyAccountSearchInput!) {
  searchSynclyAccounts(input: $input) {
    data {
      accountId
      accountName
      website
      revenue
      healthFlag
      customerStartDate
      renewalDate
      ownerUserIds
      externalIds
      customFields
      metrics
      updatedAt
    }
    pagination {
      offset
      limit
      total
    }
  }
}
"""

SEARCH_SYNCLY_OPPORTUNITIES_QUERY = """
query SearchSynclyOpportunities($input: SynclyOpportunitySearchInput!) {
  searchSynclyOpportunities(input: $input) {
    data {
      opportunityId
      name
      stageName
      amount
      closeDate
      accountId
      isClosed
      isWon
      externalIds
      customFields
      metrics
      updatedAt
    }
    pagination {
      offset
      limit
      total
    }
  }
}
"""

SEARCH_SYNCLY_CONTACTS_QUERY = """
query SearchSynclyContacts($input: SynclyContactSearchInput!) {
  searchSynclyContacts(input: $input) {
    data {
      contactId
      firstName
      lastName
      email
      title
      phone
      accountId
      externalIds
      customFields
      metrics
      updatedAt
    }
    pagination {
      offset
      limit
      total
    }
  }
}
"""

GET_RECORD_FIELDS_QUERY = """
query GetRecordFields($targetTableName: String!, $objectType: String!) {
  getFieldMappings(targetTableName: $targetTableName) {
    id
    name
    label
    type
    targetTableName
    fieldStorage
    sourceSystem
    sourceFieldPath
    crmApiFieldName
    snowflakeColumnName
    isActive
    systemLocked
    metadata
    readonly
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

LIST_VIEWS_QUERY = """
query ListViews {
  views {
    uuid
    name
    type
    filters
    locked
    accessType
    updatedAt
  }
}
"""

GET_VIEW_QUERY = """
query GetView($uuid: ID!) {
  view(uuid: $uuid) {
    uuid
    name
    type
    filters
    locked
    accessType
    createdAt
    updatedAt
  }
}
"""

GET_ACCOUNT_QUERY = """
query GetSynclyAccount($accountId: String!) {
  synclyAccount(accountId: $accountId) {
    accountId
    accountName
    website
    revenue
    healthFlag
    customerStartDate
    renewalDate
    ownerUserIds
    sourceRecord
    customFields
    metrics
    initiatives
    externalIds
    parentAccountId
    createdAt
    updatedAt
  }
}
"""

GET_CONTACT_QUERY = """
query GetSynclyContact($contactId: String!) {
  synclyContact(contactId: $contactId) {
    id
    firstName
    lastName
    email
    title
    phone
    accountId
    sourceRecord
    customFields
    metrics
    externalIds
    createdAt
    updatedAt
  }
}
"""

GET_OPPORTUNITY_QUERY = """
query GetSynclyOpportunity($opportunityId: String!) {
  synclyOpportunity(opportunityId: $opportunityId) {
    id
    name
    stageName
    amount
    closeDate
    accountId
    isClosed
    isWon
    sourceRecord
    customFields
    metrics
    externalIds
    createdAt
    updatedAt
  }
}
"""

METRIC_DRILLDOWN_QUERY = """
query MetricDrilldown($input: MetricDrilldownInput!) {
  metricDrilldown(input: $input) {
    config {
      uuid
      fieldId
      sourceDataType
      targetEntityType
      queryEngine
      timeField
      lookbackDays
      aggregationMethod
      filters
      sidebarType
      lastSyncedAt
    }
    meetings {
      uuid
      name
      startDateTime
      endDateTime
      timezone
      accounts {
        accountId
        accountName
      }
    }
    emailThreads {
      id
      numberOfEmails
      lastEmailTimestamp
      emails {
        id
        messageId
        subject
        direction
        messageTimestamp
        snippet
        from {
          email
        }
      }
    }
    total
    pagination {
      total
      offset
      limit
      hasMore
    }
  }
}
"""

UPSERT_FIELD_OBJECT_VALUE_MUTATION = """
mutation UpsertFieldObjectValue($input: UpsertFieldObjectValueInput!) {
  upsertFieldObjectValue(input: $input) {
    success
    crmWritebackSuccess
    esIndexSuccess
  }
}
"""

UPDATE_ACCOUNT_OWNER_MUTATION = """
mutation UpdateAccountOwner($input: UpdateAccountOwnerInput!) {
  updateAccountOwner(input: $input)
}
"""

UPDATE_CONTACT_ACCOUNT_MUTATION = """
mutation UpdateContactAccount($input: UpdateContactAccountInput!) {
  updateContactAccount(input: $input) {
    contactId
    accountId
    updatedAt
  }
}
"""

CREATE_CONTACT_MUTATION = """
mutation NewContact($input: NewContactInput!) {
  newContact(input: $input) {
    contact {
      id
      email
      firstName
      lastName
      title
      accountId
      updatedAt
    }
  }
}
"""

FIELD_BY_NAME_QUERY = """
query FieldByName($name: String!, $objectType: String!) {
  fieldByName(name: $name, objectType: $objectType) {
    id
    name
    label
    type
    metadata
    fieldOptions {
      id
      value
      label
    }
  }
}
"""

ENTITY_UPLOADS_QUERY = """
query EntityUploads($input: EntityUploadsInput!) {
  entityUploads(input: $input) {
    status
    data {
      uuid
      schemaUuid
      primaryId
      parentId
      data
    }
    pagination {
      offset
      limit
      total
    }
  }
}
"""

SEARCH_QUERY_BY_OBJECT = {
    "accounts": SEARCH_SYNCLY_ACCOUNTS_QUERY,
    "contacts": SEARCH_SYNCLY_CONTACTS_QUERY,
    "opportunities": SEARCH_SYNCLY_OPPORTUNITIES_QUERY,
}

SEARCH_OPERATION_BY_OBJECT = {
    "accounts": "SearchSynclyAccounts",
    "contacts": "SearchSynclyContacts",
    "opportunities": "SearchSynclyOpportunities",
}

SEARCH_PAYLOAD_KEY_BY_OBJECT = {
    "accounts": "searchSynclyAccounts",
    "contacts": "searchSynclyContacts",
    "opportunities": "searchSynclyOpportunities",
}

DETAIL_QUERY_BY_OBJECT = {
    "accounts": GET_ACCOUNT_QUERY,
    "contacts": GET_CONTACT_QUERY,
    "opportunities": GET_OPPORTUNITY_QUERY,
}

DETAIL_OPERATION_BY_OBJECT = {
    "accounts": "GetSynclyAccount",
    "contacts": "GetSynclyContact",
    "opportunities": "GetSynclyOpportunity",
}

DETAIL_PAYLOAD_KEY_BY_OBJECT = {
    "accounts": "synclyAccount",
    "contacts": "synclyContact",
    "opportunities": "synclyOpportunity",
}

DETAIL_ID_VARIABLE_BY_OBJECT = {
    "accounts": "accountId",
    "contacts": "contactId",
    "opportunities": "opportunityId",
}


def _require_non_empty_string(value: Any, *, field_name: str, tool_name: str) -> str:
    if not isinstance(value, str):
        raise ToolError(f"{field_name} must be a string", tool_name=tool_name)
    trimmed = value.strip()
    if not trimmed:
        raise ToolError(f"{field_name} is required", tool_name=tool_name)
    return trimmed


def _normalize_limit(limit: int, *, tool_name: str, max_limit: int = 100) -> int:
    if not isinstance(limit, int):
        raise ToolError("limit must be an integer", tool_name=tool_name)
    if limit <= 0:
        raise ToolError("limit must be greater than 0", tool_name=tool_name)
    if limit > max_limit:
        raise ToolError(
            f"limit must be less than or equal to {max_limit}",
            tool_name=tool_name,
        )
    return limit


def _normalize_offset(offset: int, *, tool_name: str) -> int:
    if not isinstance(offset, int):
        raise ToolError("offset must be an integer", tool_name=tool_name)
    if offset < 0:
        raise ToolError("offset must be greater than or equal to 0", tool_name=tool_name)
    return offset


def _coerce_record_object_type_or_none(value: Any) -> RecordObjectType | None:
    if not isinstance(value, str):
        return None
    normalized_value = value.strip().lower()
    aliases: dict[str, RecordObjectType] = {
        "account": "accounts",
        "accounts": "accounts",
        "contact": "contacts",
        "contacts": "contacts",
        "opportunity": "opportunities",
        "opportunities": "opportunities",
    }
    return aliases.get(normalized_value)


def _normalize_object_type(value: str, *, tool_name: str) -> RecordObjectType:
    raw_value = _require_non_empty_string(value, field_name="object_type", tool_name=tool_name)
    normalized = _coerce_record_object_type_or_none(raw_value)
    if normalized is None:
        raise ToolError(
            "object_type must be one of: account/accounts, contact/contacts, opportunity/opportunities",
            tool_name=tool_name,
        )
    return normalized


def _normalize_object_types(
    objects: list[RecordObjectTypeInput],
    *,
    tool_name: str,
) -> list[RecordObjectType]:
    if not isinstance(objects, list) or len(objects) == 0:
        raise ToolError(
            "objects must be a non-empty list",
            tool_name=tool_name,
        )

    normalized: list[RecordObjectType] = []
    for raw_value in objects:
        normalized_value = _normalize_object_type(raw_value, tool_name=tool_name)
        if normalized_value not in normalized:
            normalized.append(normalized_value)
    return normalized


def _infer_unambiguous_record_object_type(
    requested_object_types: list[RecordObjectType],
    records: list[dict[str, Any]],
) -> RecordObjectType | None:
    if len(requested_object_types) == 1:
        return requested_object_types[0]

    observed_object_types = {
        object_type
        for record in records
        if (object_type := _coerce_record_object_type_or_none(record.get("object_type"))) is not None
    }
    if len(observed_object_types) == 1:
        return next(iter(observed_object_types))
    return None


def _ensure_metadata_cache() -> dict[RecordObjectType, RecordMetadata]:
    request_cache = ensure_request_cache()
    cache = request_cache.get("records_metadata")
    if not isinstance(cache, dict):
        cache = {}
        request_cache["records_metadata"] = cache
    return cache


def _normalize_rep_ids(
    rep_ids: list[str] | None,
    *,
    tool_name: str,
) -> list[str] | None:
    if rep_ids is None:
        return None
    if not isinstance(rep_ids, list):
        raise ToolError("rep_ids must be a list of strings", tool_name=tool_name)

    normalized: list[str] = []
    for rep_id in rep_ids:
        normalized.append(_require_non_empty_string(rep_id, field_name="rep_ids[]", tool_name=tool_name))
    return normalized


def _normalize_optional_field_kind(
    field_kind: str | None,
    *,
    tool_name: str,
) -> FieldKind | None:
    if field_kind is not None:
        normalized = _require_non_empty_string(field_kind, field_name="field_kind", tool_name=tool_name).lower()
        if normalized not in {"builtin", "custom", "metric"}:
            raise ToolError(
                "field_kind must be one of: builtin, custom, metric",
                tool_name=tool_name,
            )
        return normalized
    return None


def _resolve_filter_path(
    field_name: str,
    field_kind: FieldKind,
    operator: str,
    *,
    tool_name: str,
) -> str:
    if field_kind == "metric":
        if operator in {"contains", "not_contains"}:
            raise ToolError(
                "metric filters do not support contains or not_contains",
                tool_name=tool_name,
            )
        return f"metrics.{field_name}.value"

    if field_kind == "custom":
        if operator in {"contains", "not_contains"}:
            return f"customFields.{field_name}.searchable"
        if operator in {"eq", "is", "neq", "is_not", "in", "not_in"}:
            return f"customFields.{field_name}.value.keyword"
        return f"customFields.{field_name}.value"

    return field_name


def _translate_field_filter(
    raw_filter: dict[str, Any],
    *,
    field_mappings: list[dict[str, Any]],
    object_definition: list[dict[str, Any]],
    tool_name: str,
) -> dict[str, Any]:
    if not isinstance(raw_filter, dict):
        raise ToolError(
            "Each field filter must be an object",
            tool_name=tool_name,
        )

    field_name = _require_non_empty_string(raw_filter.get("field"), field_name="field", tool_name=tool_name)
    operator = _require_non_empty_string(raw_filter.get("operator"), field_name="operator", tool_name=tool_name).lower()
    resolved_field_name, field_kind, _builtin_field = _resolve_search_field(
        field_name,
        raw_filter.get("field_kind"),
        field_mappings=field_mappings,
        object_definition=object_definition,
        tool_name=tool_name,
    )
    path = _resolve_filter_path(
        resolved_field_name,
        field_kind,
        operator,
        tool_name=tool_name,
    )
    value = raw_filter.get("value")
    second_value = raw_filter.get("value2")

    if operator in {"eq", "is"}:
        if value is None:
            raise ToolError("value is required for eq filters", tool_name=tool_name)
        return {"term": {path: value}}

    if operator in {"neq", "is_not"}:
        if value is None:
            raise ToolError("value is required for neq filters", tool_name=tool_name)
        return {"bool": {"must_not": [{"term": {path: value}}]}}

    if operator == "in":
        if not isinstance(value, list) or len(value) == 0:
            raise ToolError("value must be a non-empty list for in filters", tool_name=tool_name)
        return {"terms": {path: value}}

    if operator == "not_in":
        if not isinstance(value, list) or len(value) == 0:
            raise ToolError(
                "value must be a non-empty list for not_in filters",
                tool_name=tool_name,
            )
        return {"bool": {"must_not": [{"terms": {path: value}}]}}

    if operator == "contains":
        text_value = _require_non_empty_string(value, field_name="value", tool_name=tool_name)
        return {
            "wildcard": {
                path: {
                    "value": f"*{text_value}*",
                    "case_insensitive": True,
                }
            }
        }

    if operator == "not_contains":
        text_value = _require_non_empty_string(value, field_name="value", tool_name=tool_name)
        return {
            "bool": {
                "must_not": [
                    {
                        "wildcard": {
                            path: {
                                "value": f"*{text_value}*",
                                "case_insensitive": True,
                            }
                        }
                    }
                ]
            }
        }

    if operator in {"gt", "gte", "lt", "lte"}:
        if value is None:
            raise ToolError(
                f"value is required for {operator} filters",
                tool_name=tool_name,
            )
        return {"range": {path: {operator: value}}}

    if operator == "between":
        if value is None or second_value is None:
            raise ToolError(
                "value and value2 are required for between filters",
                tool_name=tool_name,
            )
        return {"range": {path: {"gte": value, "lte": second_value}}}

    if operator == "is_empty":
        return {
            "bool": {
                "should": [
                    {"bool": {"must_not": [{"exists": {"field": path}}]}},
                    {"term": {path: ""}},
                ],
                "minimum_should_match": 1,
            }
        }

    if operator == "is_not_empty":
        return {"exists": {"field": path}}

    raise ToolError(
        f"Unsupported filter operator: {operator}",
        tool_name=tool_name,
    )


def _resolve_sort_path(
    sort_field: str | None,
    sort_field_kind: str | None,
    *,
    field_mappings: list[dict[str, Any]],
    object_definition: list[dict[str, Any]],
    tool_name: str,
) -> str | None:
    if sort_field is None:
        return None

    resolved_field_name, field_kind, builtin_field = _resolve_search_field(
        sort_field,
        sort_field_kind,
        field_mappings=field_mappings,
        object_definition=object_definition,
        tool_name=tool_name,
    )

    if field_kind == "metric":
        return f"metrics.{resolved_field_name}.value"
    if field_kind == "custom":
        return f"customFields.{resolved_field_name}.value"

    builtin_type = builtin_field.get("type") if isinstance(builtin_field, dict) else None
    if isinstance(builtin_type, str) and builtin_type.lower() == "text":
        return f"{resolved_field_name}.keyword"
    return resolved_field_name


def _normalize_sort_order(sort_order: str | None, *, tool_name: str) -> SortOrder:
    if sort_order is None:
        return "asc"
    normalized = _require_non_empty_string(sort_order, field_name="sort_order", tool_name=tool_name).lower()
    if normalized not in {"asc", "desc"}:
        raise ToolError(
            "sort_order must be 'asc' or 'desc'",
            tool_name=tool_name,
        )
    return normalized


async def _build_search_input(
    object_type: RecordObjectType,
    *,
    query: str | None,
    rep_ids: list[str] | None,
    field_filters: list[dict[str, Any]] | None,
    sort_field: str | None,
    sort_field_kind: str | None,
    sort_order: str | None,
    limit: int,
    offset: int,
    tool_name: str,
) -> dict[str, Any]:
    search_input: dict[str, Any] = {
        "limit": _normalize_limit(limit, tool_name=tool_name),
        "offset": _normalize_offset(offset, tool_name=tool_name),
    }
    field_mappings: list[dict[str, Any]] = []
    object_definition: list[dict[str, Any]] = []

    if query is not None:
        normalized_query = _require_non_empty_string(query, field_name="query", tool_name=tool_name)
        search_input["query"] = normalized_query

    normalized_rep_ids = _normalize_rep_ids(rep_ids, tool_name=tool_name)
    if normalized_rep_ids is not None:
        search_input["repIds"] = normalized_rep_ids

    if field_filters is not None or sort_field is not None:
        raw_field_mappings, raw_object_definition = await _load_record_metadata(
            object_type,
            tool_name=tool_name,
        )
        field_mappings = [mapping for mapping in raw_field_mappings if isinstance(mapping, dict)]
        object_definition = [definition for definition in raw_object_definition if isinstance(definition, dict)]

    if field_filters is not None:
        if not isinstance(field_filters, list):
            raise ToolError(
                "field_filters must be a list of filter objects",
                tool_name=tool_name,
            )
        translated_filters = [
            _translate_field_filter(
                raw_filter,
                field_mappings=field_mappings,
                object_definition=object_definition,
                tool_name=tool_name,
            )
            for raw_filter in field_filters
        ]
        search_input["filters"] = translated_filters

    resolved_sort_path = _resolve_sort_path(
        sort_field,
        sort_field_kind,
        field_mappings=field_mappings,
        object_definition=object_definition,
        tool_name=tool_name,
    )
    if resolved_sort_path is not None:
        search_input["sorting"] = {
            "field": resolved_sort_path,
            "order": _normalize_sort_order(sort_order, tool_name=tool_name),
        }

    return search_input


def _format_contact_display_name(record: dict[str, Any]) -> str | None:
    first_name = record.get("firstName")
    last_name = record.get("lastName")

    if isinstance(first_name, str) and first_name.strip():
        if isinstance(last_name, str) and last_name.strip():
            return f"{first_name.strip()} {last_name.strip()}"
        return first_name.strip()
    if isinstance(last_name, str) and last_name.strip():
        return last_name.strip()

    email = record.get("email")
    if isinstance(email, str) and email.strip():
        return email.strip()
    return None


# Field mappings for compact record representations.
# Each entry is (output_key, source_key_or_callable).
_SEARCH_FIELDS: dict[RecordObjectType, list[tuple[str, str | None]]] = {
    "accounts": [
        ("id", "accountId"),
        ("display_name", "accountName"),
        ("website", "website"),
        ("revenue", "revenue"),
        ("health_flag", "healthFlag"),
        ("customer_start_date", "customerStartDate"),
        ("renewal_date", "renewalDate"),
        ("owner_user_ids", "ownerUserIds"),
    ],
    "contacts": [
        ("id", "contactId"),
        ("display_name", None),  # special-cased below
        ("first_name", "firstName"),
        ("last_name", "lastName"),
        ("email", "email"),
        ("title", "title"),
        ("phone", "phone"),
        ("account_id", "accountId"),
    ],
    "opportunities": [
        ("id", "opportunityId"),
        ("display_name", "name"),
        ("name", "name"),
        ("stage_name", "stageName"),
        ("amount", "amount"),
        ("close_date", "closeDate"),
        ("account_id", "accountId"),
        ("is_closed", "isClosed"),
        ("is_won", "isWon"),
    ],
}

_COMMON_TAIL = [
    ("external_ids", "externalIds"),
    ("custom_fields", "customFields"),
    ("metrics", "metrics"),
    ("updated_at", "updatedAt"),
]


def _compact_search_record(
    object_type: RecordObjectType,
    record: dict[str, Any],
) -> dict[str, Any]:
    out: dict[str, Any] = {"object_type": object_type}
    for out_key, src_key in _SEARCH_FIELDS[object_type]:
        if src_key is None:
            out[out_key] = _format_contact_display_name(record)
        else:
            val = record.get(src_key)
            if val is not None:
                out[out_key] = val
    for out_key, src_key in _COMMON_TAIL:
        val = record.get(src_key)
        if val is not None:
            out[out_key] = val
    return out


async def _search_object(
    object_type: RecordObjectType,
    *,
    query: str | None,
    rep_ids: list[str] | None,
    field_filters: list[dict[str, Any]] | None,
    sort_field: str | None,
    sort_field_kind: str | None,
    sort_order: str | None,
    limit: int,
    offset: int,
    tool_name: str,
) -> dict[str, Any]:
    search_input = await _build_search_input(
        object_type,
        query=query,
        rep_ids=rep_ids,
        field_filters=field_filters,
        sort_field=sort_field,
        sort_field_kind=sort_field_kind,
        sort_order=sort_order,
        limit=limit,
        offset=offset,
        tool_name=tool_name,
    )
    response = await execute_graphql(
        SEARCH_OPERATION_BY_OBJECT[object_type],
        SEARCH_QUERY_BY_OBJECT[object_type],
        {"input": search_input},
        tool_name=tool_name,
    )
    payload = extract_graphql_payload(
        response,
        SEARCH_PAYLOAD_KEY_BY_OBJECT[object_type],
        tool_name=tool_name,
    )
    if not isinstance(payload, dict):
        raise ToolError(
            f"Expected {SEARCH_PAYLOAD_KEY_BY_OBJECT[object_type]} to be an object",
            tool_name=tool_name,
        )

    raw_records = payload.get("data")
    if not isinstance(raw_records, list):
        raise ToolError(
            f"Expected {SEARCH_PAYLOAD_KEY_BY_OBJECT[object_type]}.data to be a list",
            tool_name=tool_name,
        )

    pagination = payload.get("pagination")
    if not isinstance(pagination, dict):
        pagination = {}

    return {
        "object_type": object_type,
        "records": [_compact_search_record(object_type, record) for record in raw_records if isinstance(record, dict)],
        "pagination": {
            "offset": pagination.get("offset"),
            "limit": pagination.get("limit"),
            "total": pagination.get("total"),
        },
    }


async def _load_record_metadata(
    object_type: RecordObjectType,
    *,
    tool_name: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    cache = _ensure_metadata_cache()
    cached_metadata = cache.get(object_type)
    if cached_metadata is not None:
        return cached_metadata

    response = await execute_graphql(
        "GetRecordFields",
        GET_RECORD_FIELDS_QUERY,
        {"targetTableName": object_type, "objectType": object_type},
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
    metadata: RecordMetadata = (field_mappings, object_definition)
    cache[object_type] = metadata
    logger.debug(
        "Loaded record metadata",
        data={
            "object_type": object_type,
            "field_mapping_count": len(field_mappings),
            "object_definition_count": len(object_definition),
        },
    )
    return metadata


def _field_options_from_metadata(metadata: Any) -> list[dict[str, Any]] | None:
    if not isinstance(metadata, dict):
        return None
    raw_options = metadata.get("options")
    if not isinstance(raw_options, list):
        return None

    options: list[dict[str, Any]] = []
    for raw_option in raw_options:
        if not isinstance(raw_option, dict):
            continue
        value = raw_option.get("value")
        if value is None:
            continue
        option: dict[str, Any] = {
            "value": str(value),
            "label": raw_option.get("label"),
        }
        if "color" in raw_option:
            option["color"] = raw_option.get("color")
        if "icon" in raw_option:
            option["icon"] = raw_option.get("icon")
        options.append(option)

    if len(options) == 0:
        return None
    return options


def _compact_field_mapping(mapping: dict[str, Any]) -> dict[str, Any]:
    readonly = mapping.get("readonly")
    is_metric = bool(readonly) and bool(mapping.get("systemLocked"))
    field_data: dict[str, Any] = {
        "id": mapping.get("id"),
        "name": mapping.get("name"),
        "label": mapping.get("label"),
        "type": mapping.get("type"),
        "readonly": readonly,
        "is_metric": is_metric,
    }
    options = _field_options_from_metadata(mapping.get("metadata"))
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
        field_data["readonly"] = field_mapping.get("readonly")
        options = _field_options_from_metadata(field_mapping.get("metadata"))
        if options is not None:
            field_data["options"] = options
    return field_data


def _find_in_list_by_name(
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


def _find_field_mapping(
    field_mappings: list[dict[str, Any]],
    *,
    field_name: str | None,
    field_id: str | None,
    tool_name: str,
) -> dict[str, Any]:
    if field_id is not None:
        normalized_id = _require_non_empty_string(field_id, field_name="field_id", tool_name=tool_name)
        for mapping in field_mappings:
            if isinstance(mapping, dict) and str(mapping.get("id")) == normalized_id:
                return mapping
        raise ToolError(f"No field mapping found for field_id `{normalized_id}`", tool_name=tool_name)

    if field_name is None:
        raise ToolError("Provide field_name or field_id", tool_name=tool_name)

    normalized_name = _require_non_empty_string(field_name, field_name="field_name", tool_name=tool_name)
    result = _find_in_list_by_name(field_mappings, normalized_name)
    if result is not None:
        return result
    raise ToolError(f"No field mapping found for field_name `{field_name}`", tool_name=tool_name)


def _find_field_mapping_or_none(
    field_mappings: list[dict[str, Any]],
    *,
    field_name: str,
) -> dict[str, Any] | None:
    return _find_in_list_by_name(field_mappings, field_name)


def _find_builtin_field_or_none(
    object_definition: list[dict[str, Any]],
    *,
    field_name: str,
) -> dict[str, Any] | None:
    return _find_in_list_by_name(object_definition, field_name)


def _resolve_search_field(
    field_name: str,
    field_kind: str | None,
    *,
    field_mappings: list[dict[str, Any]],
    object_definition: list[dict[str, Any]],
    tool_name: str,
) -> tuple[str, FieldKind, dict[str, Any] | None]:
    normalized_field_name = _require_non_empty_string(field_name, field_name="field_name", tool_name=tool_name)
    explicit_kind = _normalize_optional_field_kind(field_kind, tool_name=tool_name)

    mapping = _find_field_mapping_or_none(field_mappings, field_name=normalized_field_name)
    builtin_field = _find_builtin_field_or_none(object_definition, field_name=normalized_field_name)

    if explicit_kind == "metric":
        if not mapping or not (mapping.get("readonly") and mapping.get("systemLocked")):
            raise ToolError(
                f"Field `{normalized_field_name}` is not a metric field",
                tool_name=tool_name,
            )
        return str(mapping.get("name") or normalized_field_name), "metric", mapping

    if explicit_kind == "custom":
        if not mapping or (mapping.get("readonly") and mapping.get("systemLocked")):
            raise ToolError(
                f"Field `{normalized_field_name}` is not a custom field",
                tool_name=tool_name,
            )
        return str(mapping.get("name") or normalized_field_name), "custom", mapping

    if explicit_kind == "builtin":
        return (
            str((builtin_field or {}).get("name") or normalized_field_name),
            "builtin",
            builtin_field,
        )

    if builtin_field:
        return str(builtin_field.get("name") or normalized_field_name), "builtin", builtin_field

    if mapping:
        inferred_kind: FieldKind = "metric" if mapping.get("readonly") and mapping.get("systemLocked") else "custom"
        return str(mapping.get("name") or normalized_field_name), inferred_kind, mapping

    # Log diagnostic context so we can trace *why* resolution failed in Datadog.
    # The standard path (builtin via getSynclyObjectDefinition, mapping via
    # getFieldMappings) should cover all valid field names including camelCase.
    # If we reach here, the metadata was likely empty/stale or the field name
    # is genuinely invalid.
    builtin_names = [d.get("name") for d in object_definition if isinstance(d, dict)]
    mapping_names = [d.get("name") for d in field_mappings if isinstance(d, dict)]
    logger.warning(
        "Field resolution failed",
        data={
            "field_name": normalized_field_name,
            "tool_name": tool_name,
            "field_mapping_count": len(field_mappings),
            "field_mapping_names": mapping_names[:10],
            "object_definition_count": len(object_definition),
            "object_definition_names": builtin_names[:10],
        },
    )

    raise ToolError(
        f"No API field metadata found for `{normalized_field_name}`. "
        "Use get_record_fields() to inspect valid fields or pass field_kind explicitly.",
        tool_name=tool_name,
    )


_DETAIL_FIELDS: dict[RecordObjectType, list[tuple[str, str]]] = {
    "accounts": [
        ("id", "accountId"),
        ("name", "accountName"),
        ("domain", "website"),
        ("owner_user_ids", "ownerUserIds"),
    ],
    "contacts": [
        ("id", "id"),
        ("first_name", "firstName"),
        ("last_name", "lastName"),
        ("email", "email"),
        ("title", "title"),
        ("phone", "phone"),
        ("account_id", "accountId"),
    ],
    "opportunities": [
        ("id", "id"),
        ("name", "name"),
        ("stage_name", "stageName"),
        ("amount", "amount"),
        ("close_date", "closeDate"),
        ("account_id", "accountId"),
        ("is_closed", "isClosed"),
        ("is_won", "isWon"),
    ],
}

_COMMON_DETAIL_TAIL = [
    ("source_record", "sourceRecord"),
    ("custom_fields", "customFields"),
    ("metrics", "metrics"),
    ("external_ids", "externalIds"),
    ("created_at", "createdAt"),
    ("updated_at", "updatedAt"),
]


def _compact_detail_record(
    object_type: RecordObjectType,
    detail: dict[str, Any],
) -> dict[str, Any]:
    out: dict[str, Any] = {"object_type": object_type}
    for out_key, src_key in _DETAIL_FIELDS[object_type]:
        val = detail.get(src_key)
        if val is not None:
            out[out_key] = val
    for out_key, src_key in _COMMON_DETAIL_TAIL:
        val = detail.get(src_key)
        if val is not None:
            out[out_key] = val
    return out


async def _get_record_detail(
    object_type: RecordObjectType,
    record_id: str,
    *,
    tool_name: str,
) -> dict[str, Any]:
    normalized_id = _require_non_empty_string(record_id, field_name="record_id", tool_name=tool_name)
    variable_name = DETAIL_ID_VARIABLE_BY_OBJECT[object_type]
    response = await execute_graphql(
        DETAIL_OPERATION_BY_OBJECT[object_type],
        DETAIL_QUERY_BY_OBJECT[object_type],
        {variable_name: normalized_id},
        tool_name=tool_name,
    )
    detail = extract_graphql_payload(
        response,
        DETAIL_PAYLOAD_KEY_BY_OBJECT[object_type],
        tool_name=tool_name,
    )
    if detail is None:
        raise ToolError(
            f"No {object_type[:-1]} found for id `{normalized_id}`",
            tool_name=tool_name,
        )
    if not isinstance(detail, dict):
        raise ToolError(
            f"Expected {DETAIL_PAYLOAD_KEY_BY_OBJECT[object_type]} to be an object",
            tool_name=tool_name,
        )
    return _compact_detail_record(object_type, detail)


def _build_mapping_field_reference(mapping: dict[str, Any]) -> dict[str, Any]:
    return {
        "field_uuid": str(mapping.get("id")),
        "name": mapping.get("name"),
        "label": mapping.get("label"),
        "readonly": mapping.get("readonly"),
    }


def _build_builtin_field_reference(
    field_definition: dict[str, Any],
    field_mapping: dict[str, Any] | None,
) -> dict[str, Any]:
    field_name = str(field_definition.get("name"))
    field_uuid = (
        str(field_mapping.get("id"))
        if isinstance(field_mapping, dict) and field_mapping.get("id") is not None
        else field_name
    )
    readonly = field_mapping.get("readonly") if isinstance(field_mapping, dict) else False
    return {
        "field_uuid": field_uuid,
        "name": field_name,
        "label": field_definition.get("label"),
        "readonly": readonly,
    }


def _resolve_upsert_field_reference(
    field_mappings: list[dict[str, Any]],
    object_definition: list[dict[str, Any]],
    *,
    field_name: str | None,
    field_id: str | None,
    tool_name: str,
) -> dict[str, Any]:
    if field_id is not None:
        normalized_id = _require_non_empty_string(field_id, field_name="field_id", tool_name=tool_name)
        for mapping in field_mappings:
            if not isinstance(mapping, dict):
                continue
            if str(mapping.get("id")) == normalized_id:
                return _build_mapping_field_reference(mapping)

        builtin_field = _find_builtin_field_or_none(object_definition, field_name=normalized_id)
        if builtin_field is not None:
            matching_mapping = _find_field_mapping_or_none(
                field_mappings,
                field_name=str(builtin_field.get("name") or normalized_id),
            )
            return _build_builtin_field_reference(builtin_field, matching_mapping)

        raise ToolError(
            f"No field mapping found for field_id `{normalized_id}`",
            tool_name=tool_name,
        )

    if field_name is None:
        raise ToolError(
            "Provide field_name or field_id",
            tool_name=tool_name,
        )

    normalized_name = _require_non_empty_string(field_name, field_name="field_name", tool_name=tool_name)
    builtin_field = _find_builtin_field_or_none(object_definition, field_name=normalized_name)
    if builtin_field is not None:
        matching_mapping = _find_field_mapping_or_none(
            field_mappings,
            field_name=str(builtin_field.get("name") or normalized_name),
        )
        return _build_builtin_field_reference(builtin_field, matching_mapping)

    mapping = _find_field_mapping_or_none(field_mappings, field_name=normalized_name)
    if mapping is not None:
        return _build_mapping_field_reference(mapping)

    raise ToolError(
        f"No field mapping found for field_name `{field_name}`",
        tool_name=tool_name,
    )


async def _search_records_impl(
    *,
    query: str,
    objects: list[RecordObjectTypeInput],
    rep_ids: list[str] | None,
    limit: int,
    tool_name: str,
) -> dict[str, Any]:
    normalized_query = _require_non_empty_string(query, field_name="query", tool_name=tool_name)
    normalized_limit = _normalize_limit(limit, tool_name=tool_name, max_limit=50)
    object_types = _normalize_object_types(objects, tool_name=tool_name)
    normalized_rep_ids = _normalize_rep_ids(rep_ids, tool_name=tool_name)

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

    merged_records: list[dict[str, Any]] = []
    for result in results:
        merged_records.extend(result["records"])

    truncated = merged_records[:normalized_limit]

    counts_by_object: dict[str, int] = {}
    for record in truncated:
        obj_type = record.get("object_type", "unknown")
        counts_by_object[obj_type] = counts_by_object.get(obj_type, 0) + 1

    response: dict[str, Any] = {
        "records": truncated,
        "count": len(truncated),
        "counts_by_object": counts_by_object,
        "object_types": object_types,
    }
    inferred_object_type = _infer_unambiguous_record_object_type(object_types, truncated)
    if inferred_object_type is not None:
        response["object_type"] = inferred_object_type
    return response


async def _list_records_impl(
    object_type: RecordObjectType,
    *,
    query: str | None,
    rep_ids: list[str] | None,
    field_filters: list[dict[str, Any]] | None,
    sort_field: str | None,
    sort_field_kind: str | None,
    sort_order: str | None,
    limit: int,
    offset: int,
    tool_name: str,
) -> dict[str, Any]:
    result = await _search_object(
        object_type,
        query=query,
        rep_ids=rep_ids,
        field_filters=field_filters,
        sort_field=sort_field,
        sort_field_kind=sort_field_kind,
        sort_order=sort_order,
        limit=limit,
        offset=offset,
        tool_name=tool_name,
    )
    return {
        "object_type": object_type,
        "records": result["records"],
        "count": len(result["records"]),
        "pagination": result["pagination"],
    }


def _extract_view_filters(view_filters: Any) -> list[dict[str, Any]]:
    if not isinstance(view_filters, dict):
        return []

    raw_filter_groups = view_filters.get("filterGroups")
    if isinstance(raw_filter_groups, list):
        flattened_group_filters: list[dict[str, Any]] = []
        for raw_group in raw_filter_groups:
            if not isinstance(raw_group, dict):
                continue
            group_filters = raw_group.get("filters")
            if not isinstance(group_filters, list):
                continue
            flattened_group_filters.extend(raw_filter for raw_filter in group_filters if isinstance(raw_filter, dict))
        if flattened_group_filters:
            return flattened_group_filters

    raw_filters = view_filters.get("filters")
    if not isinstance(raw_filters, list):
        return []

    flattened_filters: list[dict[str, Any]] = []
    for raw_filter in raw_filters:
        if not isinstance(raw_filter, dict):
            continue
        nested_filters = raw_filter.get("filters")
        if isinstance(nested_filters, list):
            flattened_filters.extend(
                nested_filter for nested_filter in nested_filters if isinstance(nested_filter, dict)
            )
            continue
        flattened_filters.append(raw_filter)

    return flattened_filters


def _extract_view_columns(view_filters: Any) -> list[str]:
    if not isinstance(view_filters, dict):
        return []

    raw_fields = view_filters.get("fields")
    if not isinstance(raw_fields, list):
        return []

    ordered_fields: list[tuple[int, str]] = []
    for raw_field in raw_fields:
        if not isinstance(raw_field, dict):
            continue
        field_id = raw_field.get("id")
        if not isinstance(field_id, str) or not field_id.strip():
            continue
        order = raw_field.get("order")
        if not isinstance(order, int):
            order = 0
        ordered_fields.append((order, field_id.strip()))

    ordered_fields.sort(key=lambda item: item[0])
    return [field_id for _, field_id in ordered_fields]


def _format_view_filter_value(value: Any) -> str:
    if isinstance(value, list):
        return ", ".join(str(item) for item in value)
    return str(value)


def _summarize_view_filter(filter_config: dict[str, Any]) -> str | None:
    field = filter_config.get("field")
    if not isinstance(field, dict):
        return None

    field_name = field.get("label") or field.get("name") or field.get("id")
    if not isinstance(field_name, str) or not field_name.strip():
        return None

    comparison = filter_config.get("comparison")
    if comparison is True:
        return f"{field_name} eq true"
    if comparison is False:
        return f"{field_name} eq false"

    if not isinstance(comparison, str) or not comparison.strip():
        return field_name

    if comparison in {"is_empty", "is_not_empty", "any"}:
        return f"{field_name} {comparison}"

    value = filter_config.get("value")
    if value is None:
        return f"{field_name} {comparison}"

    if comparison == "between" and filter_config.get("value2") is not None:
        second_value = _format_view_filter_value(filter_config.get("value2"))
        return f"{field_name} between {_format_view_filter_value(value)} and {second_value}"

    return f"{field_name} {comparison} {_format_view_filter_value(value)}"


def _translate_view_filter_to_record_filter(
    filter_config: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    field = filter_config.get("field")
    if not isinstance(field, dict):
        return None, None

    field_name = field.get("name") or field.get("id")
    if not isinstance(field_name, str) or not field_name.strip():
        return None, _summarize_view_filter(filter_config)

    comparison = filter_config.get("comparison")
    translated: dict[str, Any] = {"field": field_name.strip()}

    if comparison == "any":
        return None, None

    if comparison is True or comparison is False:
        translated["operator"] = "eq"
        translated["value"] = comparison
        return translated, None

    if not isinstance(comparison, str):
        return None, _summarize_view_filter(filter_config)

    if comparison == "is":
        value = filter_config.get("value")
        translated["operator"] = "in" if isinstance(value, list) else "is"
    elif comparison == "is_not":
        value = filter_config.get("value")
        translated["operator"] = "not_in" if isinstance(value, list) else "is_not"
    elif comparison in {
        "contains",
        "not_contains",
        "eq",
        "neq",
        "gt",
        "gte",
        "lt",
        "lte",
        "between",
        "is_empty",
        "is_not_empty",
    }:
        translated["operator"] = comparison
    else:
        return None, _summarize_view_filter(filter_config)

    if "value" in filter_config and filter_config.get("value") is not None:
        translated["value"] = filter_config.get("value")
    if "value2" in filter_config and filter_config.get("value2") is not None:
        translated["value2"] = filter_config.get("value2")
    return translated, None


def _build_view_list_records_input(
    object_type: RecordObjectType,
    view_filters: Any,
) -> tuple[dict[str, Any], list[str]]:
    list_records_input: dict[str, Any] = {"object_type": object_type}
    translated_filters: list[dict[str, Any]] = []
    unsupported_filters: list[str] = []

    for filter_config in _extract_view_filters(view_filters):
        translated_filter, unsupported_filter = _translate_view_filter_to_record_filter(filter_config)
        if translated_filter is not None:
            translated_filters.append(translated_filter)
        elif unsupported_filter is not None:
            unsupported_filters.append(unsupported_filter)

    if translated_filters:
        list_records_input["field_filters"] = translated_filters

    if isinstance(view_filters, dict):
        sorting = view_filters.get("sorting")
        if isinstance(sorting, dict):
            sort_field = sorting.get("field")
            if isinstance(sort_field, str) and sort_field.strip():
                list_records_input["sort_field"] = sort_field.strip()
            sort_order = sorting.get("order")
            if isinstance(sort_order, str) and sort_order.strip():
                list_records_input["sort_order"] = sort_order.strip().lower()

    return list_records_input, unsupported_filters


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="search_records",
    label="Search Records",
    description=(
        "Search warehouse-backed records by fuzzy name. You must specify which object types to search. "
        "Use objects=['accounts'] for account lookups, or objects=['accounts', 'contacts', 'opportunities'] "
        "when the type is truly unknown. "
        "Returns {records: [{id, name, object_type, ...}], count: int, counts_by_object: {type: count}}."
    ),
    tags=["records", "search", "graphql"],
    group="Records",
    icon="table_cells",
    source_type="records",
)
async def search_records(
    query: str,
    objects: list[RecordObjectTypeInput],
    rep_ids: list[str] | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """
    Search across warehouse-backed account, opportunity, and contact records.

    Args:
        query: Fuzzy name search string (e.g. "Acme", "John").
        objects: Object types to search. Use ["accounts"] for account
            lookups, or multiple types when the category is unknown.
        rep_ids: Scope to records owned by these reps.
            Pass ["self"] for the current user.
        limit: Max records to return across all requested object types.
            Must be between 1 and 50.
    """
    return await _search_records_impl(
        query=query,
        objects=objects,
        rep_ids=rep_ids,
        limit=limit,
        tool_name="search_records",
    )


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="list_records",
    label="List Records",
    description=(
        "Search or filter warehouse-backed account, opportunity, or contact records. "
        "`object_type` accepts account/accounts, contact/contacts, "
        "opportunity/opportunities. Returns "
        "{records: [{id, name, fields...}], total: int, hasMore: bool}."
    ),
    tags=["records", "list", "graphql"],
    group="Records",
    icon="table_cells",
    source_type="records",
)
def list_records(
    object_type: RecordObjectTypeInput,
    query: str | None = None,
    rep_ids: list[str] | None = None,
    field_filters: list[dict[str, Any]] | None = None,
    sort_field: str | None = None,
    sort_field_kind: FieldKind | None = None,
    sort_order: SortOrder | None = None,
    limit: int = 25,
    offset: int = 0,
) -> AwaitableToolStream:
    """
    Search or filter records for one object type.

    Args:
        object_type: Record type to query.
        query: Fuzzy name search string to filter records by display name.
        rep_ids: Scope to records owned by these reps. Pass ["self"] for the current user.
        field_filters: Filter objects. Operators: eq, neq, gt, gte,
            lt, lte, contains, not_contains, in, not_in. Set
            field_kind to "custom" or "metric" for non-builtin
            fields.
        sort_field: Field name to sort by. Call get_record_fields
            first to discover available field names.
        sort_field_kind: Set to "custom" or "metric" when sorting on
            a non-builtin field. Defaults to builtin if omitted.
        sort_order: Sort direction.
        limit: Max records to return. Must be between 1 and 100.
        offset: Pagination offset. Must be >= 0.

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
    object_type: RecordObjectTypeInput,
    query: str | None,
    rep_ids: list[str] | None,
    field_filters: list[dict[str, Any]] | None,
    sort_field: str | None,
    sort_field_kind: FieldKind | None,
    sort_order: SortOrder | None,
    limit: int,
    offset: int,
) -> AsyncIterator[ToolProgress | dict[str, Any]]:
    yield ToolProgress(phase="normalizing", status="Preparing records query")
    normalized_object_type = _normalize_object_type(object_type, tool_name="list_records")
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
async def get_record_fields(object_type: RecordObjectTypeInput) -> dict[str, Any]:
    """
    Load field metadata before filtering on custom fields or metrics.

    Accepted object_type values: account/accounts, contact/contacts,
    opportunity/opportunities. The API contract is canonicalized to the
    plural forms: accounts, contacts, opportunities.
    """
    normalized_object_type = _normalize_object_type(object_type, tool_name="get_record_fields")
    field_mappings, object_definition = await _load_record_metadata(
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
                _find_field_mapping_or_none(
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
    object_type: RecordObjectTypeInput,
    record_id: str,
) -> dict[str, Any]:
    """Load one record detail payload by object type and record ID."""
    normalized_object_type = _normalize_object_type(object_type, tool_name="get_record")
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
    agent=[RECORDS_AGENT_NAME, MAIN_AGENT_NAME],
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
    object_type: RecordObjectTypeInput | None = None,
) -> dict[str, Any]:
    """List saved records views and return compact view summaries."""
    normalized_object_type: RecordObjectType | None = None
    if object_type is not None:
        normalized_object_type = _normalize_object_type(object_type, tool_name="list_views")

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
        view_object_type = _coerce_record_object_type_or_none(raw_view.get("type"))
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
        "-- the list_records_input can be passed directly to list_records."
    ),
    tags=["records", "views", "graphql"],
    group="Records",
    icon="eye",
    source_type="records",
)
async def get_view(view_uuid: str) -> dict[str, Any]:
    """Load one saved records view by UUID."""
    normalized_view_uuid = _require_non_empty_string(view_uuid, field_name="view_uuid", tool_name="get_view")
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

    object_type = _coerce_record_object_type_or_none(payload.get("type"))
    if object_type is None:
        raise ToolError(
            f"View `{normalized_view_uuid}` is not a records table view",
            tool_name="get_view",
        )

    view_filters = payload.get("filters")
    columns = _extract_view_columns(view_filters)
    active_filters = _extract_view_filters(view_filters)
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
    object_type: RecordObjectTypeInput,
    record_id: str,
    field_name: str | None = None,
    field_id: str | None = None,
    limit: int = 20,
    offset: int = 0,
    thread_id: str | None = None,
    meeting_uuid: str | None = None,
) -> dict[str, Any]:
    """
    Expand a metric field into underlying meeting or email evidence.

    Args:
        object_type: Record type.
        record_id: Record to drill down on.
        field_name: Metric field name to expand. Use values from get_record_fields. Provide field_name or field_id.
        field_id: Metric field ID to expand. Use IDs from get_record_fields. Provide field_name or field_id.
        limit: Max evidence items to return. Must be between 1 and 100.
        offset: Pagination offset. Must be >= 0.
        thread_id: Narrow results to a specific email thread.
        meeting_uuid: Narrow results to a specific meeting.
    """
    normalized_object_type = _normalize_object_type(object_type, tool_name="record_metric_drilldown")
    normalized_record_id = _require_non_empty_string(
        record_id, field_name="record_id", tool_name="record_metric_drilldown"
    )
    normalized_limit = _normalize_limit(limit, tool_name="record_metric_drilldown", max_limit=100)
    normalized_offset = _normalize_offset(offset, tool_name="record_metric_drilldown")

    field_mappings, _ = await _load_record_metadata(
        normalized_object_type,
        tool_name="record_metric_drilldown",
    )
    mapping = _find_field_mapping(
        [mapping for mapping in field_mappings if isinstance(mapping, dict)],
        field_name=field_name,
        field_id=field_id,
        tool_name="record_metric_drilldown",
    )
    if not (mapping.get("readonly") and mapping.get("systemLocked")):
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
    if thread_id is not None:
        drilldown_input["threadId"] = _require_non_empty_string(
            thread_id, field_name="thread_id", tool_name="record_metric_drilldown"
        )
    if meeting_uuid is not None:
        drilldown_input["meetingUuid"] = _require_non_empty_string(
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
)
async def update_record_field(
    object_type: RecordObjectTypeInput,
    record_id: str,
    value: str,
    field_name: str | None = None,
    field_id: str | None = None,
) -> dict[str, Any]:
    """
    Update a mapped field by field_name or field_id.

    Args:
        object_type: Record type.
        record_id: Record to update.
        value: New field value, always as a string (even for numeric fields).
        field_name: Field to update by name. Use values from get_record_fields. Provide field_name or field_id.
        field_id: Field to update by ID. Use IDs from get_record_fields. Provide field_name or field_id.
    """
    normalized_object_type = _normalize_object_type(object_type, tool_name="update_record_field")
    normalized_record_id = _require_non_empty_string(record_id, field_name="record_id", tool_name="update_record_field")
    normalized_value = _require_non_empty_string(value, field_name="value", tool_name="update_record_field")

    field_mappings, object_definition = await _load_record_metadata(
        normalized_object_type,
        tool_name="update_record_field",
    )
    field_reference = _resolve_upsert_field_reference(
        [mapping for mapping in field_mappings if isinstance(mapping, dict)],
        [field for field in object_definition if isinstance(field, dict)],
        field_name=field_name,
        field_id=field_id,
        tool_name="update_record_field",
    )
    if field_reference.get("readonly"):
        raise ToolError(
            f"Field `{field_reference.get('name')}` is readonly",
            tool_name="update_record_field",
        )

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
        "writeback": {
            "crm": payload.get("crmWritebackSuccess"),
            "es": payload.get("esIndexSuccess"),
        },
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
)
async def update_account_owner(account_id: str, owner_user_id: str) -> dict[str, Any]:
    """Update an account owner."""
    normalized_account_id = _require_non_empty_string(
        account_id, field_name="account_id", tool_name="update_account_owner"
    )
    normalized_owner_user_id = _require_non_empty_string(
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
)
async def update_contact_account(
    contact_id: str,
    account_id: str | None = None,
) -> dict[str, Any]:
    """Update the account assignment for a contact."""
    normalized_contact_id = _require_non_empty_string(
        contact_id, field_name="contact_id", tool_name="update_contact_account"
    )
    normalized_account_id: str | None = None
    if account_id is not None:
        normalized_account_id = _require_non_empty_string(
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
    name="create_contact",
    label="Create Contact",
    description="Create a new contact through the GraphQL API.",
    tags=["records", "contacts", "create", "graphql"],
    group="Records",
    icon="user_plus",
    source_type="records",
)
async def create_contact(
    first_name: str,
    last_name: str,
    email: str,
    record_id: str | None = None,
    meeting_uuid: str | None = None,
) -> dict[str, Any]:
    """Create a new contact."""
    input_payload: dict[str, Any] = {
        "firstName": _require_non_empty_string(first_name, field_name="first_name", tool_name="create_contact"),
        "lastName": _require_non_empty_string(last_name, field_name="last_name", tool_name="create_contact"),
        "email": _require_non_empty_string(email, field_name="email", tool_name="create_contact"),
    }
    if record_id is not None:
        input_payload["recordId"] = _require_non_empty_string(
            record_id, field_name="record_id", tool_name="create_contact"
        )
    if meeting_uuid is not None:
        input_payload["meetingUuid"] = _require_non_empty_string(
            meeting_uuid, field_name="meeting_uuid", tool_name="create_contact"
        )

    response = await execute_graphql(
        "NewContact",
        CREATE_CONTACT_MUTATION,
        {"input": input_payload},
        tool_name="create_contact",
    )
    payload = extract_graphql_payload(
        response,
        "newContact",
        tool_name="create_contact",
    )
    if not isinstance(payload, dict):
        raise ToolError(
            "Expected newContact to return an object",
            tool_name="create_contact",
        )

    contact = payload.get("contact")
    if not isinstance(contact, dict):
        raise ToolError(
            "Expected newContact.contact to return a contact",
            tool_name="create_contact",
        )

    return {
        "success": True,
        "contact": {
            "id": contact.get("id"),
            "first_name": contact.get("firstName"),
            "last_name": contact.get("lastName"),
            "email": contact.get("email"),
            "title": contact.get("title"),
            "account_id": contact.get("accountId"),
            "updated_at": contact.get("updatedAt"),
        },
    }


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="describe_picklist",
    label="Describe Picklist",
    description="Get picklist/dropdown values for a specific field.",
    tags=["records", "fields", "picklist", "graphql"],
    group="Records",
    icon="list_bullet",
    source_type="records",
)
async def describe_picklist(
    field_name: str,
    object_type: str,
) -> dict[str, Any]:
    """
    Get active picklist values for a field.

    Args:
        field_name: The field name.
        object_type: The object type (e.g. 'accounts', 'contacts', 'opportunities').
    """
    normalized_field_name = _require_non_empty_string(
        field_name, field_name="field_name", tool_name="describe_picklist"
    )
    normalized_object_type = _require_non_empty_string(
        object_type, field_name="object_type", tool_name="describe_picklist"
    )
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
    name="search_custom_objects",
    label="Search Custom Objects",
    description=(
        "Search custom entity data such as Intercom conversations, Hotglue objects, "
        "or any zero-copy entity uploads. Requires the entity schema UUID."
    ),
    tags=["records", "entities", "custom", "graphql"],
    group="Records",
    icon="table_cells",
    source_type="records",
)
async def search_custom_objects(
    entity_uuid: str,
    account_id: str | None = None,
    parent_id: str | None = None,
    filters: dict[str, Any] | None = None,
    sorting: dict[str, Any] | None = None,
    offset: int = 0,
    limit: int = 20,
) -> dict[str, Any]:
    """
    Query custom/zero-copy entity data (Intercom conversations, Hotglue objects, etc.).

    Args:
        entity_uuid: The entity schema UUID (identifies which custom object type to query).
        account_id: Optional account ID to scope results to a specific account.
        parent_id: Optional parent record ID for child entity lookups.
        filters: Optional ES filter JSON.
        sorting: Optional sorting specification.
        offset: Pagination offset.
        limit: Max results (capped at 100).
    """
    normalized_entity_uuid = _require_non_empty_string(
        entity_uuid, field_name="entity_uuid", tool_name="search_custom_objects"
    )
    normalized_limit = _normalize_limit(limit, tool_name="search_custom_objects", max_limit=100)
    normalized_offset = _normalize_offset(offset, tool_name="search_custom_objects")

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
    if filters is not None:
        variables["filters"] = filters
    if sorting is not None:
        variables["sorting"] = sorting

    response = await execute_graphql(
        "EntityUploads",
        ENTITY_UPLOADS_QUERY,
        {"input": variables},
        tool_name="search_custom_objects",
    )
    payload = extract_graphql_payload(response, "entityUploads", tool_name="search_custom_objects")
    if not isinstance(payload, dict):
        raise ToolError("Expected entityUploads to return an object", tool_name="search_custom_objects")

    records = payload.get("data") or []
    pagination = payload.get("pagination") or {}

    return {
        "records": records,
        "total": pagination.get("total", 0),
        "offset": pagination.get("offset", normalized_offset),
        "limit": pagination.get("limit", normalized_limit),
        "status": payload.get("status"),
    }
