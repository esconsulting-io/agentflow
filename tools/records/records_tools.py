"""
Warehouse-backed records tools for RecordsAgent.

These tools use the API GraphQL layer so request Auth0 context flows through the
shared GraphQL client just like meetings and emails.
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from framework.base_client import depends_on_client
from framework.decorators import tool
from framework.exceptions import ToolError
from tools.internal.graphql_helper import execute_graphql

RECORDS_AGENT_NAME = "RecordsAgent"

RecordObjectType = Literal["accounts", "opportunities", "contacts"]
FieldKind = Literal["builtin", "custom", "metric"]
SortOrder = Literal["asc", "desc"]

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
      ownerUserId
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

GET_ACCOUNT_QUERY = """
query GetSynclyAccount($accountId: String!) {
  synclyAccount(accountId: $accountId) {
    id
    name
    domain
    ownerUserId
    sourceRecord
    customSynclyFields {
      uuid
      id
      fieldUuid
      objectType
      objectUuid
      value
      createdAt
      updatedAt
    }
    customFields
    metrics
    externalIds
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
    customSynclyFields {
      uuid
      id
      fieldUuid
      objectType
      objectUuid
      value
      createdAt
      updatedAt
    }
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
    customSynclyFields {
      uuid
      id
      fieldUuid
      objectType
      objectUuid
      value
      createdAt
      updatedAt
    }
    customFields
    metrics
    externalIds
    createdAt
    updatedAt
  }
}
"""

METRIC_FIELD_CONFIG_QUERY = """
query MetricFieldConfig($fieldId: Int!) {
  metricFieldConfig(fieldId: $fieldId) {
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
      attendees {
        email
        name
        responseStatus
      }
      account {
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

BUILTIN_FIELDS_BY_OBJECT: dict[str, set[str]] = {
    "accounts": {
        "accountId",
        "accountName",
        "website",
        "revenue",
        "healthFlag",
        "customerStartDate",
        "renewalDate",
        "ownerUserId",
        "updatedAt",
    },
    "contacts": {
        "contactId",
        "firstName",
        "lastName",
        "email",
        "title",
        "phone",
        "accountId",
        "updatedAt",
    },
    "opportunities": {
        "opportunityId",
        "name",
        "stageName",
        "amount",
        "closeDate",
        "accountId",
        "isClosed",
        "isWon",
        "updatedAt",
    },
}

KEYWORD_SORT_FIELDS_BY_OBJECT: dict[str, set[str]] = {
    "accounts": {"accountId", "accountName", "website", "healthFlag", "ownerUserId"},
    "contacts": {"contactId", "firstName", "lastName", "email", "title", "phone", "accountId"},
    "opportunities": {"opportunityId", "name", "stageName", "accountId"},
}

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


def _extract_required_payload(
    response: dict[str, Any],
    key: str,
    *,
    tool_name: str,
) -> Any:
    if key in response:
        return response[key]
    data = response.get("data")
    if isinstance(data, dict) and key in data:
        return data[key]
    raise ToolError(
        f"Missing required GraphQL key `{key}` in {tool_name} response",
        tool_name=tool_name,
    )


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


def _normalize_object_type(value: str, *, tool_name: str) -> RecordObjectType:
    normalized = _require_non_empty_string(
        value, field_name="object_type", tool_name=tool_name
    ).lower()
    if normalized not in {"accounts", "contacts", "opportunities"}:
        raise ToolError(
            "object_type must be one of: accounts, contacts, opportunities",
            tool_name=tool_name,
        )
    return normalized


def _normalize_object_types(
    objects: list[str] | None,
    *,
    tool_name: str,
) -> list[RecordObjectType]:
    if objects is None:
        return ["accounts", "opportunities", "contacts"]
    if not isinstance(objects, list) or len(objects) == 0:
        raise ToolError(
            "objects must be a non-empty list when provided",
            tool_name=tool_name,
        )

    normalized: list[RecordObjectType] = []
    for raw_value in objects:
        normalized_value = _normalize_object_type(raw_value, tool_name=tool_name)
        if normalized_value not in normalized:
            normalized.append(normalized_value)
    return normalized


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
        normalized.append(
            _require_non_empty_string(rep_id, field_name="rep_ids[]", tool_name=tool_name)
        )
    return normalized


def _infer_field_kind(
    object_type: RecordObjectType,
    field_name: str,
    field_kind: str | None,
    *,
    tool_name: str,
) -> FieldKind:
    if field_kind is not None:
        normalized = _require_non_empty_string(
            field_kind, field_name="field_kind", tool_name=tool_name
        ).lower()
        if normalized not in {"builtin", "custom", "metric"}:
            raise ToolError(
                "field_kind must be one of: builtin, custom, metric",
                tool_name=tool_name,
            )
        return normalized

    if field_name in BUILTIN_FIELDS_BY_OBJECT[object_type]:
        return "builtin"
    return "custom"


def _resolve_filter_path(
    object_type: RecordObjectType,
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
        return f"customFields.{field_name}.value"

    if field_name not in BUILTIN_FIELDS_BY_OBJECT[object_type]:
        if operator in {"contains", "not_contains"}:
            return f"customFields.{field_name}.searchable"
        return f"customFields.{field_name}.value"

    return field_name


def _translate_field_filter(
    object_type: RecordObjectType,
    raw_filter: dict[str, Any],
    *,
    tool_name: str,
) -> dict[str, Any]:
    if not isinstance(raw_filter, dict):
        raise ToolError(
            "Each field filter must be an object",
            tool_name=tool_name,
        )

    field_name = _require_non_empty_string(
        raw_filter.get("field"), field_name="field", tool_name=tool_name
    )
    operator = _require_non_empty_string(
        raw_filter.get("operator"), field_name="operator", tool_name=tool_name
    ).lower()
    field_kind = _infer_field_kind(
        object_type,
        field_name,
        raw_filter.get("field_kind"),
        tool_name=tool_name,
    )
    path = _resolve_filter_path(
        object_type,
        field_name,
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
        text_value = _require_non_empty_string(
            value, field_name="value", tool_name=tool_name
        )
        return {
            "wildcard": {
                path: {
                    "value": f"*{text_value}*",
                    "case_insensitive": True,
                }
            }
        }

    if operator == "not_contains":
        text_value = _require_non_empty_string(
            value, field_name="value", tool_name=tool_name
        )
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
    object_type: RecordObjectType,
    sort_field: str | None,
    sort_field_kind: str | None,
    *,
    tool_name: str,
) -> str | None:
    if sort_field is None:
        return None

    normalized_field = _require_non_empty_string(
        sort_field, field_name="sort_field", tool_name=tool_name
    )
    field_kind = _infer_field_kind(
        object_type,
        normalized_field,
        sort_field_kind,
        tool_name=tool_name,
    )

    if field_kind == "metric":
        return f"metrics.{normalized_field}.value"
    if field_kind == "custom":
        return f"customFields.{normalized_field}.value"

    if normalized_field in KEYWORD_SORT_FIELDS_BY_OBJECT[object_type]:
        return f"{normalized_field}.keyword"
    return normalized_field


def _normalize_sort_order(sort_order: str | None, *, tool_name: str) -> SortOrder:
    if sort_order is None:
        return "asc"
    normalized = _require_non_empty_string(
        sort_order, field_name="sort_order", tool_name=tool_name
    ).lower()
    if normalized not in {"asc", "desc"}:
        raise ToolError(
            "sort_order must be 'asc' or 'desc'",
            tool_name=tool_name,
        )
    return normalized


def _build_search_input(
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

    if query is not None:
        normalized_query = _require_non_empty_string(
            query, field_name="query", tool_name=tool_name
        )
        search_input["query"] = normalized_query

    normalized_rep_ids = _normalize_rep_ids(rep_ids, tool_name=tool_name)
    if normalized_rep_ids is not None:
        search_input["repIds"] = normalized_rep_ids

    if field_filters is not None:
        if not isinstance(field_filters, list):
            raise ToolError(
                "field_filters must be a list of filter objects",
                tool_name=tool_name,
            )
        translated_filters = [
            _translate_field_filter(object_type, raw_filter, tool_name=tool_name)
            for raw_filter in field_filters
        ]
        search_input["filters"] = translated_filters

    resolved_sort_path = _resolve_sort_path(
        object_type,
        sort_field,
        sort_field_kind,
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


def _compact_search_record(
    object_type: RecordObjectType,
    record: dict[str, Any],
) -> dict[str, Any]:
    if object_type == "accounts":
        return {
            "object_type": "accounts",
            "id": record.get("accountId"),
            "display_name": record.get("accountName"),
            "account_id": record.get("accountId"),
            "account_name": record.get("accountName"),
            "website": record.get("website"),
            "revenue": record.get("revenue"),
            "health_flag": record.get("healthFlag"),
            "customer_start_date": record.get("customerStartDate"),
            "renewal_date": record.get("renewalDate"),
            "owner_user_id": record.get("ownerUserId"),
            "external_ids": record.get("externalIds"),
            "custom_fields": record.get("customFields"),
            "metrics": record.get("metrics"),
            "updated_at": record.get("updatedAt"),
        }

    if object_type == "contacts":
        return {
            "object_type": "contacts",
            "id": record.get("contactId"),
            "display_name": _format_contact_display_name(record),
            "contact_id": record.get("contactId"),
            "first_name": record.get("firstName"),
            "last_name": record.get("lastName"),
            "email": record.get("email"),
            "title": record.get("title"),
            "phone": record.get("phone"),
            "account_id": record.get("accountId"),
            "external_ids": record.get("externalIds"),
            "custom_fields": record.get("customFields"),
            "metrics": record.get("metrics"),
            "updated_at": record.get("updatedAt"),
        }

    return {
        "object_type": "opportunities",
        "id": record.get("opportunityId"),
        "display_name": record.get("name"),
        "opportunity_id": record.get("opportunityId"),
        "name": record.get("name"),
        "stage_name": record.get("stageName"),
        "amount": record.get("amount"),
        "close_date": record.get("closeDate"),
        "account_id": record.get("accountId"),
        "is_closed": record.get("isClosed"),
        "is_won": record.get("isWon"),
        "external_ids": record.get("externalIds"),
        "custom_fields": record.get("customFields"),
        "metrics": record.get("metrics"),
        "updated_at": record.get("updatedAt"),
    }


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
    search_input = _build_search_input(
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
    payload = _extract_required_payload(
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
        "records": [
            _compact_search_record(object_type, record)
            for record in raw_records
            if isinstance(record, dict)
        ],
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
    response = await execute_graphql(
        "GetRecordFields",
        GET_RECORD_FIELDS_QUERY,
        {"targetTableName": object_type, "objectType": object_type},
        tool_name=tool_name,
    )
    field_mappings = _extract_required_payload(
        response,
        "getFieldMappings",
        tool_name=tool_name,
    )
    object_definition = _extract_required_payload(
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
    metadata = mapping.get("metadata")
    readonly = mapping.get("readonly")
    system_locked = mapping.get("systemLocked")

    is_metric = bool(readonly) and bool(system_locked)
    field_data: dict[str, Any] = {
        "id": mapping.get("id"),
        "name": mapping.get("name"),
        "label": mapping.get("label"),
        "type": mapping.get("type"),
        "field_storage": mapping.get("fieldStorage"),
        "source_system": mapping.get("sourceSystem"),
        "source_field_path": mapping.get("sourceFieldPath"),
        "crm_api_field_name": mapping.get("crmApiFieldName"),
        "snowflake_column_name": mapping.get("snowflakeColumnName"),
        "is_active": mapping.get("isActive"),
        "readonly": readonly,
        "system_locked": system_locked,
        "is_metric": is_metric,
        "metadata": metadata,
    }
    options = _field_options_from_metadata(metadata)
    if options is not None:
        field_data["options"] = options
    return field_data


def _compact_builtin_field(field_definition: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": field_definition.get("name"),
        "label": field_definition.get("label"),
        "type": field_definition.get("type"),
        "mysql_column_name": field_definition.get("mysqlColumnName"),
        "snowflake_column_name": field_definition.get("snowflakeColumnName"),
    }


def _find_field_mapping(
    field_mappings: list[dict[str, Any]],
    *,
    field_name: str | None,
    field_id: str | None,
    tool_name: str,
) -> dict[str, Any]:
    if field_id is not None:
        normalized_id = _require_non_empty_string(
            field_id, field_name="field_id", tool_name=tool_name
        )
        for mapping in field_mappings:
            if not isinstance(mapping, dict):
                continue
            if str(mapping.get("id")) == normalized_id:
                return mapping
        raise ToolError(
            f"No field mapping found for field_id `{normalized_id}`",
            tool_name=tool_name,
        )

    if field_name is None:
        raise ToolError(
            "Provide field_name or field_id",
            tool_name=tool_name,
        )

    normalized_name = _require_non_empty_string(
        field_name, field_name="field_name", tool_name=tool_name
    ).lower()

    for mapping in field_mappings:
        if not isinstance(mapping, dict):
            continue
        mapping_name = mapping.get("name")
        if isinstance(mapping_name, str) and mapping_name.lower() == normalized_name:
            return mapping

    for mapping in field_mappings:
        if not isinstance(mapping, dict):
            continue
        mapping_label = mapping.get("label")
        if isinstance(mapping_label, str) and mapping_label.lower() == normalized_name:
            return mapping

    raise ToolError(
        f"No field mapping found for field_name `{field_name}`",
        tool_name=tool_name,
    )


def _compact_detail_record(
    object_type: RecordObjectType,
    detail: dict[str, Any],
) -> dict[str, Any]:
    if object_type == "accounts":
        return {
            "object_type": "accounts",
            "id": detail.get("id"),
            "account_id": detail.get("id"),
            "name": detail.get("name"),
            "domain": detail.get("domain"),
            "owner_user_id": detail.get("ownerUserId"),
            "source_record": detail.get("sourceRecord"),
            "custom_syncly_fields": detail.get("customSynclyFields"),
            "custom_fields": detail.get("customFields"),
            "metrics": detail.get("metrics"),
            "external_ids": detail.get("externalIds"),
            "created_at": detail.get("createdAt"),
            "updated_at": detail.get("updatedAt"),
        }

    if object_type == "contacts":
        return {
            "object_type": "contacts",
            "id": detail.get("id"),
            "contact_id": detail.get("id"),
            "first_name": detail.get("firstName"),
            "last_name": detail.get("lastName"),
            "email": detail.get("email"),
            "title": detail.get("title"),
            "phone": detail.get("phone"),
            "account_id": detail.get("accountId"),
            "source_record": detail.get("sourceRecord"),
            "custom_syncly_fields": detail.get("customSynclyFields"),
            "custom_fields": detail.get("customFields"),
            "metrics": detail.get("metrics"),
            "external_ids": detail.get("externalIds"),
            "created_at": detail.get("createdAt"),
            "updated_at": detail.get("updatedAt"),
        }

    return {
        "object_type": "opportunities",
        "id": detail.get("id"),
        "opportunity_id": detail.get("id"),
        "name": detail.get("name"),
        "stage_name": detail.get("stageName"),
        "amount": detail.get("amount"),
        "close_date": detail.get("closeDate"),
        "account_id": detail.get("accountId"),
        "is_closed": detail.get("isClosed"),
        "is_won": detail.get("isWon"),
        "source_record": detail.get("sourceRecord"),
        "custom_syncly_fields": detail.get("customSynclyFields"),
        "custom_fields": detail.get("customFields"),
        "metrics": detail.get("metrics"),
        "external_ids": detail.get("externalIds"),
        "created_at": detail.get("createdAt"),
        "updated_at": detail.get("updatedAt"),
    }


async def _get_record_detail(
    object_type: RecordObjectType,
    record_id: str,
    *,
    tool_name: str,
) -> dict[str, Any]:
    normalized_id = _require_non_empty_string(
        record_id, field_name="record_id", tool_name=tool_name
    )
    variable_name = DETAIL_ID_VARIABLE_BY_OBJECT[object_type]
    response = await execute_graphql(
        DETAIL_OPERATION_BY_OBJECT[object_type],
        DETAIL_QUERY_BY_OBJECT[object_type],
        {variable_name: normalized_id},
        tool_name=tool_name,
    )
    detail = _extract_required_payload(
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


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="search_syncly_records",
    label="Search Records",
    description="Search accounts, opportunities, and contacts across the warehouse-backed records surface.",
    tags=["records", "search", "graphql"],
    group="Records",
    icon="table_cells",
    icon_type="heroicon",
    source_type="records",
)
async def search_syncly_records(
    query: str,
    objects: list[str] | None = None,
    rep_ids: list[str] | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """
    Search across warehouse-backed account, opportunity, and contact records.

    Args:
        query: Fuzzy search string.
        objects: Optional subset of object types to search.
        rep_ids: Optional rep scope. Use "self" for the current user.
        limit: Maximum records to return across all requested object types.
    """
    normalized_query = _require_non_empty_string(
        query, field_name="query", tool_name="search_syncly_records"
    )
    normalized_limit = _normalize_limit(limit, tool_name="search_syncly_records", max_limit=50)
    object_types = _normalize_object_types(
        objects, tool_name="search_syncly_records"
    )
    normalized_rep_ids = _normalize_rep_ids(
        rep_ids, tool_name="search_syncly_records"
    )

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
                tool_name="search_syncly_records",
            )
            for object_type in object_types
        ]
    )

    merged_records: list[dict[str, Any]] = []
    counts_by_object: dict[str, int] = {}
    for result in results:
        result_records = result["records"]
        counts_by_object[result["object_type"]] = len(result_records)
        merged_records.extend(result_records)

    return {
        "records": merged_records[:normalized_limit],
        "count": min(len(merged_records), normalized_limit),
        "counts_by_object": counts_by_object,
    }


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="list_accounts",
    label="List Accounts",
    description="Search or filter warehouse-backed account records.",
    tags=["records", "accounts", "graphql"],
    group="Records",
    icon="building_office",
    icon_type="heroicon",
    source_type="records",
)
async def list_accounts(
    query: str | None = None,
    rep_ids: list[str] | None = None,
    field_filters: list[dict[str, Any]] | None = None,
    sort_field: str | None = None,
    sort_field_kind: str | None = None,
    sort_order: str | None = None,
    limit: int = 25,
    offset: int = 0,
) -> dict[str, Any]:
    """
    Search or filter accounts.

    `field_filters` accepts objects like:
    {"field": "renewalDate", "operator": "gte", "value": "2026-01-01"}
    {"field": "health_score", "field_kind": "custom", "operator": "eq", "value": "green"}
    {"field": "meetings_last_30d", "field_kind": "metric", "operator": "gt", "value": 0}
    """
    result = await _search_object(
        "accounts",
        query=query,
        rep_ids=rep_ids,
        field_filters=field_filters,
        sort_field=sort_field,
        sort_field_kind=sort_field_kind,
        sort_order=sort_order,
        limit=limit,
        offset=offset,
        tool_name="list_accounts",
    )
    return {
        "accounts": result["records"],
        "count": len(result["records"]),
        "pagination": result["pagination"],
    }


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="list_opportunities",
    label="List Opportunities",
    description="Search or filter warehouse-backed opportunity records.",
    tags=["records", "opportunities", "graphql"],
    group="Records",
    icon="chart_bar_square",
    icon_type="heroicon",
    source_type="records",
)
async def list_opportunities(
    query: str | None = None,
    rep_ids: list[str] | None = None,
    field_filters: list[dict[str, Any]] | None = None,
    sort_field: str | None = None,
    sort_field_kind: str | None = None,
    sort_order: str | None = None,
    limit: int = 25,
    offset: int = 0,
) -> dict[str, Any]:
    """
    Search or filter opportunities.

    `field_filters` accepts the same shape as list_accounts.
    """
    result = await _search_object(
        "opportunities",
        query=query,
        rep_ids=rep_ids,
        field_filters=field_filters,
        sort_field=sort_field,
        sort_field_kind=sort_field_kind,
        sort_order=sort_order,
        limit=limit,
        offset=offset,
        tool_name="list_opportunities",
    )
    return {
        "opportunities": result["records"],
        "count": len(result["records"]),
        "pagination": result["pagination"],
    }


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="list_contacts",
    label="List Contacts",
    description="Search or filter warehouse-backed contact records.",
    tags=["records", "contacts", "graphql"],
    group="Records",
    icon="users",
    icon_type="heroicon",
    source_type="records",
)
async def list_contacts(
    query: str | None = None,
    rep_ids: list[str] | None = None,
    field_filters: list[dict[str, Any]] | None = None,
    sort_field: str | None = None,
    sort_field_kind: str | None = None,
    sort_order: str | None = None,
    limit: int = 25,
    offset: int = 0,
) -> dict[str, Any]:
    """
    Search or filter contacts.

    `field_filters` accepts the same shape as list_accounts.
    """
    result = await _search_object(
        "contacts",
        query=query,
        rep_ids=rep_ids,
        field_filters=field_filters,
        sort_field=sort_field,
        sort_field_kind=sort_field_kind,
        sort_order=sort_order,
        limit=limit,
        offset=offset,
        tool_name="list_contacts",
    )
    return {
        "contacts": result["records"],
        "count": len(result["records"]),
        "pagination": result["pagination"],
    }


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="get_record_fields",
    label="Get Record Fields",
    description="Load built-in fields, mapped custom columns, and metric fields for a record object type.",
    tags=["records", "fields", "metadata", "graphql"],
    group="Records",
    icon="list_bullet",
    icon_type="heroicon",
    source_type="records",
)
async def get_record_fields(object_type: str) -> dict[str, Any]:
    """
    Load field metadata before filtering on custom fields or metrics.
    """
    normalized_object_type = _normalize_object_type(
        object_type, tool_name="get_record_fields"
    )
    field_mappings, object_definition = await _load_record_metadata(
        normalized_object_type,
        tool_name="get_record_fields",
    )

    compact_fields = [
        _compact_field_mapping(mapping)
        for mapping in field_mappings
        if isinstance(mapping, dict)
    ]
    metric_fields = [field for field in compact_fields if field["is_metric"]]
    mapped_fields = [field for field in compact_fields if not field["is_metric"]]

    return {
        "object_type": normalized_object_type,
        "built_in_fields": [
            _compact_builtin_field(field)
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
    name="get_account",
    label="Get Account",
    description="Load a warehouse-backed account detail record by account ID.",
    tags=["records", "accounts", "detail", "graphql"],
    group="Records",
    icon="building_office",
    icon_type="heroicon",
    source_type="records",
)
async def get_account(account_id: str) -> dict[str, Any]:
    """Load account detail by account ID."""
    return {
        "account": await _get_record_detail(
            "accounts",
            account_id,
            tool_name="get_account",
        )
    }


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="get_contact",
    label="Get Contact",
    description="Load a warehouse-backed contact detail record by contact ID.",
    tags=["records", "contacts", "detail", "graphql"],
    group="Records",
    icon="users",
    icon_type="heroicon",
    source_type="records",
)
async def get_contact(contact_id: str) -> dict[str, Any]:
    """Load contact detail by contact ID."""
    return {
        "contact": await _get_record_detail(
            "contacts",
            contact_id,
            tool_name="get_contact",
        )
    }


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="get_opportunity",
    label="Get Opportunity",
    description="Load a warehouse-backed opportunity detail record by opportunity ID.",
    tags=["records", "opportunities", "detail", "graphql"],
    group="Records",
    icon="chart_bar_square",
    icon_type="heroicon",
    source_type="records",
)
async def get_opportunity(opportunity_id: str) -> dict[str, Any]:
    """Load opportunity detail by opportunity ID."""
    return {
        "opportunity": await _get_record_detail(
            "opportunities",
            opportunity_id,
            tool_name="get_opportunity",
        )
    }


@depends_on_client("graphql")
@tool(
    agent=RECORDS_AGENT_NAME,
    name="record_metric_drilldown",
    label="Metric Drilldown",
    description="Expand a warehouse metric field into its underlying meetings or email threads.",
    tags=["records", "metrics", "graphql"],
    group="Records",
    icon="magnifying_glass",
    icon_type="heroicon",
    source_type="records",
)
async def record_metric_drilldown(
    object_type: str,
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
    """
    normalized_object_type = _normalize_object_type(
        object_type, tool_name="record_metric_drilldown"
    )
    normalized_record_id = _require_non_empty_string(
        record_id, field_name="record_id", tool_name="record_metric_drilldown"
    )
    normalized_limit = _normalize_limit(
        limit, tool_name="record_metric_drilldown", max_limit=100
    )
    normalized_offset = _normalize_offset(
        offset, tool_name="record_metric_drilldown"
    )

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
    config_response = await execute_graphql(
        "MetricFieldConfig",
        METRIC_FIELD_CONFIG_QUERY,
        {"fieldId": resolved_field_id},
        tool_name="record_metric_drilldown",
    )
    config = _extract_required_payload(
        config_response,
        "metricFieldConfig",
        tool_name="record_metric_drilldown",
    )
    if config is None:
        raise ToolError(
            f"No metric configuration found for field `{mapping.get('name')}`",
            tool_name="record_metric_drilldown",
        )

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
    payload = _extract_required_payload(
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
    description="Update a supported account, opportunity, or contact field via GraphQL-backed field upsert.",
    tags=["records", "write", "graphql"],
    group="Records",
    icon="pencil_square",
    icon_type="heroicon",
    source_type="records",
)
async def update_record_field(
    object_type: str,
    record_id: str,
    value: str,
    field_name: str | None = None,
    field_id: str | None = None,
) -> dict[str, Any]:
    """
    Update a mapped field by field_name or field_id.
    """
    normalized_object_type = _normalize_object_type(
        object_type, tool_name="update_record_field"
    )
    normalized_record_id = _require_non_empty_string(
        record_id, field_name="record_id", tool_name="update_record_field"
    )
    normalized_value = _require_non_empty_string(
        value, field_name="value", tool_name="update_record_field"
    )

    field_mappings, _ = await _load_record_metadata(
        normalized_object_type,
        tool_name="update_record_field",
    )
    mapping = _find_field_mapping(
        [mapping for mapping in field_mappings if isinstance(mapping, dict)],
        field_name=field_name,
        field_id=field_id,
        tool_name="update_record_field",
    )
    if mapping.get("readonly"):
        raise ToolError(
            f"Field `{mapping.get('name')}` is readonly",
            tool_name="update_record_field",
        )

    response = await execute_graphql(
        "UpsertFieldObjectValue",
        UPSERT_FIELD_OBJECT_VALUE_MUTATION,
        {
            "input": {
                "fieldUuid": str(mapping.get("id")),
                "objectType": normalized_object_type,
                "objectUuid": normalized_record_id,
                "value": normalized_value,
            }
        },
        tool_name="update_record_field",
    )
    payload = _extract_required_payload(
        response,
        "upsertFieldObjectValue",
        tool_name="update_record_field",
    )
    if not isinstance(payload, dict) or not payload.get("success"):
        raise ToolError(
            f"Failed to update field `{mapping.get('name')}`",
            tool_name="update_record_field",
        )

    return {
        "success": True,
        "object_type": normalized_object_type,
        "record_id": normalized_record_id,
        "field": {
            "id": mapping.get("id"),
            "name": mapping.get("name"),
            "label": mapping.get("label"),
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
    icon_type="heroicon",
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
    payload = _extract_required_payload(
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
    icon_type="heroicon",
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
    payload = _extract_required_payload(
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
    icon_type="heroicon",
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
        "firstName": _require_non_empty_string(
            first_name, field_name="first_name", tool_name="create_contact"
        ),
        "lastName": _require_non_empty_string(
            last_name, field_name="last_name", tool_name="create_contact"
        ),
        "email": _require_non_empty_string(
            email, field_name="email", tool_name="create_contact"
        ),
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
    payload = _extract_required_payload(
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
