"""
Warehouse-backed records tools for RecordsAgent.

These tools use the API GraphQL layer so request Auth0 context flows through the
shared GraphQL client just like meetings and emails.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import date, datetime
import json
import re
from typing import Annotated, Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

from config.settings import MAIN_AGENT_NAME
from framework.base_client import depends_on_client
from framework.context.tool_context import ensure_request_cache
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.tools.progress import ToolProgress
from framework.tools.streaming import AwaitableToolStream
from framework.utils.graphql_helper import execute_graphql, extract_graphql_payload
from tools.records.queries import (
    GET_ACCOUNT_QUERY,
    GET_CONTACT_QUERY,
    GET_OPPORTUNITY_QUERY,
    SEARCH_SYNCLY_ACCOUNTS_QUERY,
    SEARCH_SYNCLY_CONTACTS_QUERY,
    SEARCH_SYNCLY_OPPORTUNITIES_QUERY,
)
from tools.records.validation import require_non_empty_string as _require_non_empty_string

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
CustomObjectFilterOperator = Literal[
    "any",
    "between",
    "contains",
    "empty",
    "endswith",
    "equals",
    "gt",
    "gte",
    "is",
    "is_false",
    "is_true",
    "isnot",
    "lt",
    "lte",
    "notcontain",
    "startswith",
]
CustomObjectFilterJoin = Literal["and", "or"]


class CustomObjectFilterNode(BaseModel):
    """Structured custom-object filter node exposed in the tool schema."""

    model_config = ConfigDict(extra="forbid")

    field: str | None = Field(
        default=None,
        description="Custom object field id from list_custom_object_schemas.",
    )
    operator: CustomObjectFilterOperator | None = Field(
        default=None,
        description="Filter operator, such as equals, contains, startswith, gt, gte, lt, lte, any, or empty.",
    )
    value: Any = Field(default=None, description="Filter value for operators that require one.")
    value2: Any = Field(default=None, description="Upper-bound value for between filters.")
    join: CustomObjectFilterJoin | None = Field(default=None, description="Nested filter join, either and or or.")
    filters: list[CustomObjectFilterNode] | None = Field(
        default=None,
        description="Nested custom object filters joined by the join value.",
    )


CustomObjectFilterNode.model_rebuild()


class CustomObjectSorting(BaseModel):
    """Structured custom-object sorting spec exposed in the tool schema."""

    model_config = ConfigDict(extra="forbid")

    field: str = Field(description="Custom object field id from list_custom_object_schemas.")
    order: SortOrder = Field(description="Sort order, either asc or desc.")


logger = get_logger()

RECORD_OFFSET_MAX = 10_000
RecordSearchLimit = Annotated[int, Field(ge=1, le=50)]
RecordPageLimit = Annotated[int, Field(ge=1, le=100)]
RecordOffset = Annotated[int, Field(ge=0, le=RECORD_OFFSET_MAX)]

SEARCH_BUILTIN_FIELD_METADATA: dict[RecordObjectType, list[dict[str, Any]]] = {
    "accounts": [
        {
            "name": "accountName",
            "label": "Account Name",
            "type": "text",
            "keywordPath": "accountName.keyword",
            "searchPath": "accountName",
            "sortPath": "accountName.keyword",
        },
        {"name": "website", "label": "Website", "type": "keyword", "searchPath": "website"},
        {"name": "revenue", "label": "Revenue", "type": "currency"},
        {"name": "healthFlag", "label": "Health Flag", "type": "keyword", "searchPath": "healthFlag"},
        {"name": "customerStartDate", "label": "Customer Start Date", "type": "date"},
        {"name": "renewalDate", "label": "Renewal Date", "type": "date"},
        {"name": "ownerUserIds", "label": "Owner User IDs", "type": "keyword"},
        {"name": "parentAccountId", "label": "Parent Account ID", "type": "keyword"},
        {"name": "childAccountIds", "label": "Child Account IDs", "type": "keyword"},
        {"name": "updatedAt", "label": "Updated At", "type": "datetime"},
    ],
    "contacts": [
        {"name": "contactId", "label": "Contact ID", "type": "keyword"},
        {
            "name": "firstName",
            "label": "First Name",
            "type": "text",
            "keywordPath": "firstName.keyword",
            "searchPath": "firstName",
            "sortPath": "firstName.keyword",
        },
        {
            "name": "lastName",
            "label": "Last Name",
            "type": "text",
            "keywordPath": "lastName.keyword",
            "searchPath": "lastName",
            "sortPath": "lastName.keyword",
        },
        {"name": "email", "label": "Email", "type": "keyword", "searchPath": "email"},
        {"name": "title", "label": "Title", "type": "keyword", "searchPath": "title"},
        {"name": "phone", "label": "Phone", "type": "keyword"},
        {"name": "accountId", "label": "Account ID", "type": "keyword"},
        {
            "name": "accountName",
            "label": "Account Name",
            "type": "text",
            "keywordPath": "accountName.keyword",
            "searchPath": "accountName",
            "sortPath": "accountName.keyword",
        },
        {"name": "updatedAt", "label": "Updated At", "type": "datetime"},
    ],
    "opportunities": [
        {"name": "opportunityId", "label": "Opportunity ID", "type": "keyword"},
        {
            "name": "name",
            "label": "Opportunity Name",
            "type": "text",
            "keywordPath": "name.keyword",
            "searchPath": "name",
            "sortPath": "name.keyword",
        },
        {
            "name": "opportunityName",
            "label": "Opportunity Name",
            "type": "text",
            "searchName": "name",
            "keywordPath": "name.keyword",
            "searchPath": "name",
            "sortPath": "name.keyword",
        },
        {"name": "stageName", "label": "Stage Name", "type": "keyword", "searchPath": "stageName"},
        {"name": "amount", "label": "Amount", "type": "currency"},
        {"name": "closeDate", "label": "Close Date", "type": "date"},
        {"name": "accountId", "label": "Account ID", "type": "keyword"},
        {
            "name": "accountName",
            "label": "Account Name",
            "type": "text",
            "keywordPath": "accountName.keyword",
            "searchPath": "accountName",
            "sortPath": "accountName.keyword",
        },
        {"name": "isClosed", "label": "Is Closed", "type": "boolean"},
        {"name": "isWon", "label": "Is Won", "type": "boolean"},
        {"name": "updatedAt", "label": "Updated At", "type": "datetime"},
    ],
}

SEARCH_BUILTIN_ALIASES: dict[RecordObjectType, dict[str, dict[str, Any]]] = {
    "accounts": {
        "parentid": {
            "searchName": "parentAccountId",
            "keywordPath": "parentAccountId",
            "searchPath": "parentAccountId",
            "sortPath": "parentAccountId",
        }
    },
    "opportunities": {
        "opportunityname": {
            "searchName": "name",
            "keywordPath": "name.keyword",
            "searchPath": "name",
            "sortPath": "name.keyword",
        }
    },
    "contacts": {},
}

GET_RECORD_FIELDS_QUERY = """
query GetRecordFields($targetTableName: String!, $objectType: String!) {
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

CUSTOM_OBJECT_SCHEMA_FIELDS = """
  uuid
  name
  slug
  hidden
  uploadType
  parentSchema
  settings
"""

CUSTOM_OBJECT_SCHEMAS_QUERY = f"""
query EntitySchemas($input: EntitySchemasInput!) {{
  entitySchemas(input: $input) {{
{CUSTOM_OBJECT_SCHEMA_FIELDS}
    childSchemas {{
{CUSTOM_OBJECT_SCHEMA_FIELDS}
    }}
  }}
}}
"""

CUSTOM_OBJECT_SCHEMA_QUERY = f"""
query EntitySchema($uuid: ID!) {{
  entitySchema(uuid: $uuid) {{
{CUSTOM_OBJECT_SCHEMA_FIELDS}
    childSchemas {{
{CUSTOM_OBJECT_SCHEMA_FIELDS}
    }}
  }}
}}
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


def _require_pagination_int(value: Any, *, field_name: str, tool_name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"{field_name} must be an integer", tool_name=tool_name)
    if not minimum <= value <= maximum:
        raise ToolError(f"{field_name} must be between {minimum} and {maximum}", tool_name=tool_name)
    return value


def _require_limit(limit: int, *, tool_name: str, max_limit: int = 100) -> int:
    return _require_pagination_int(
        limit,
        field_name="limit",
        tool_name=tool_name,
        minimum=1,
        maximum=max_limit,
    )


def _require_offset(offset: int, *, tool_name: str) -> int:
    return _require_pagination_int(
        offset,
        field_name="offset",
        tool_name=tool_name,
        minimum=0,
        maximum=RECORD_OFFSET_MAX,
    )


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


def _balanced_merge_search_records(results: list[dict[str, Any]], *, limit: int) -> list[dict[str, Any]]:
    buckets = [list(result.get("records") or []) for result in results]
    merged: list[dict[str, Any]] = []
    while len(merged) < limit and any(buckets):
        for bucket in buckets:
            if not bucket:
                continue
            merged.append(bucket.pop(0))
            if len(merged) >= limit:
                break
    return merged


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


def _validate_email(value: str, *, field_name: str, tool_name: str) -> str:
    email = _require_non_empty_string(value, field_name=field_name, tool_name=tool_name)
    local, separator, domain = email.partition("@")
    if not local or separator != "@" or "." not in domain or domain.startswith(".") or domain.endswith("."):
        raise ToolError(f"{field_name} must be a valid email address", tool_name=tool_name)
    return email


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


def _field_name_from_filter(raw_filter: dict[str, Any], *, tool_name: str) -> str:
    raw_field = raw_filter.get("field")

    if isinstance(raw_field, dict):
        for key in ("name", "id"):
            value = raw_field.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
            if isinstance(value, int):
                return str(value)
        raise ToolError("field must include a name or id", tool_name=tool_name)

    if isinstance(raw_field, int):
        return str(raw_field)
    return _require_non_empty_string(raw_field, field_name="field", tool_name=tool_name)


def _field_kind_from_filter(raw_filter: dict[str, Any]) -> Any:
    return raw_filter.get("field_kind")


FIELD_FILTER_OPERATORS = frozenset(
    {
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
    }
)
FIELD_FILTER_KEYS = frozenset({"field", "field_kind", "operator", "value", "value2"})


def _validate_filter_operator(raw_filter: dict[str, Any], *, tool_name: str) -> str:
    operator = _require_non_empty_string(raw_filter.get("operator"), field_name="operator", tool_name=tool_name)
    if operator not in FIELD_FILTER_OPERATORS:
        raise ToolError(f"Unsupported filter operator: {operator}", tool_name=tool_name)
    return operator


def _resolve_filter_path(
    field_name: str,
    field_kind: FieldKind,
    operator: str,
    *,
    field_metadata: dict[str, Any] | None,
    tool_name: str,
) -> str:
    if field_kind == "metric":
        if _is_initiative_mapping(field_metadata):
            return _initiative_path(field_name, "metricValue")
        if _is_score_mapping(field_metadata):
            return _score_path(field_name)
        if _is_churn_likelihood_mapping(field_metadata):
            if operator in {"eq", "is", "neq", "is_not", "in", "not_in"}:
                return "metrics.churnLikelihood.risk_band.keyword"
            return "metrics.churnLikelihood.churn_score"
        if operator in {"contains", "not_contains", "starts_with", "ends_with"}:
            raise ToolError(
                "metric filters do not support text matching operators",
                tool_name=tool_name,
            )
        return _metric_value_path(field_name, field_metadata)

    if field_kind == "custom":
        if operator in {"contains", "not_contains", "starts_with", "ends_with"}:
            return f"customFields.{field_name}.searchable"
        if operator in {"eq", "is", "neq", "is_not", "in", "not_in"}:
            return _custom_field_value_path(field_name, field_metadata, exact=True)
        return _custom_field_value_path(field_name, field_metadata, exact=False)

    if isinstance(field_metadata, dict):
        if operator in {"contains", "not_contains", "starts_with", "ends_with"}:
            search_path = field_metadata.get("searchPath")
            if isinstance(search_path, str) and search_path.strip():
                return search_path.strip()
        if operator in {"eq", "is", "neq", "is_not", "in", "not_in"}:
            keyword_path = field_metadata.get("keywordPath")
            if isinstance(keyword_path, str) and keyword_path.strip():
                return keyword_path.strip()
        if operator in {"is_empty", "is_not_empty"}:
            exists_path = field_metadata.get("existsPath") or field_metadata.get("rangePath")
            if isinstance(exists_path, str) and exists_path.strip():
                return exists_path.strip()
        range_path = field_metadata.get("rangePath")
        if isinstance(range_path, str) and range_path.strip():
            return range_path.strip()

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
    unknown_keys = set(raw_filter) - FIELD_FILTER_KEYS
    if unknown_keys:
        formatted_keys = ", ".join(sorted(unknown_keys))
        raise ToolError(f"Unsupported field filter key(s): {formatted_keys}", tool_name=tool_name)

    field_name = _field_name_from_filter(raw_filter, tool_name=tool_name)
    operator = _validate_filter_operator(raw_filter, tool_name=tool_name)
    resolved_field_name, field_kind, field_metadata = _resolve_search_field(
        field_name,
        _field_kind_from_filter(raw_filter),
        field_mappings=field_mappings,
        object_definition=object_definition,
        tool_name=tool_name,
    )
    path = _resolve_filter_path(
        resolved_field_name,
        field_kind,
        operator,
        field_metadata=field_metadata,
        tool_name=tool_name,
    )
    value = raw_filter.get("value")
    second_value = raw_filter.get("value2")

    if operator in {"eq", "is"}:
        if value is None:
            raise ToolError("value is required for eq filters", tool_name=tool_name)
        if isinstance(value, list):
            if len(value) == 0:
                raise ToolError("value must be a non-empty scalar or list for eq/is filters", tool_name=tool_name)
            return {"terms": {path: value}}
        return {"term": {path: value}}

    if operator in {"neq", "is_not"}:
        if value is None:
            raise ToolError("value is required for neq filters", tool_name=tool_name)
        if isinstance(value, list):
            if len(value) == 0:
                raise ToolError(
                    "value must be a non-empty scalar or list for neq/is_not filters",
                    tool_name=tool_name,
                )
            return {"bool": {"must_not": [{"terms": {path: value}}]}}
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

    if operator == "starts_with":
        text_value = _require_non_empty_string(value, field_name="value", tool_name=tool_name)
        return {
            "wildcard": {
                path: {
                    "value": f"{text_value}*",
                    "case_insensitive": True,
                }
            }
        }

    if operator == "ends_with":
        text_value = _require_non_empty_string(value, field_name="value", tool_name=tool_name)
        return {
            "wildcard": {
                path: {
                    "value": f"*{text_value}",
                    "case_insensitive": True,
                }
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


def _resolve_sorting_config(
    sort_field: str | None,
    sort_field_kind: str | None,
    sort_order: str | None,
    *,
    field_mappings: list[dict[str, Any]],
    object_definition: list[dict[str, Any]],
    tool_name: str,
) -> dict[str, Any] | None:
    if sort_field is None:
        return None

    order = _normalize_sort_order(sort_order, tool_name=tool_name)
    resolved_field_name, field_kind, field_metadata = _resolve_search_field(
        sort_field,
        sort_field_kind,
        field_mappings=field_mappings,
        object_definition=object_definition,
        tool_name=tool_name,
    )

    if field_kind == "metric":
        return _metric_sorting_config(resolved_field_name, field_metadata, order)

    if isinstance(field_metadata, dict):
        sort_path = field_metadata.get("sortPath")
        if isinstance(sort_path, str) and sort_path.strip():
            return {"field": sort_path.strip(), "order": order}
    if field_kind == "custom":
        return {
            "field": _custom_field_value_path(resolved_field_name, field_metadata, exact=True),
            "order": order,
        }
    builtin_type = field_metadata.get("type") if isinstance(field_metadata, dict) else None
    if isinstance(builtin_type, str) and builtin_type.lower() == "text":
        return {"field": f"{resolved_field_name}.keyword", "order": order}
    return {"field": resolved_field_name, "order": order}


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


def _augment_search_object_definition(
    object_type: RecordObjectType,
    object_definition: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    aliases = SEARCH_BUILTIN_ALIASES[object_type]
    local_fields = SEARCH_BUILTIN_FIELD_METADATA[object_type]
    local_by_name = {_lower_string(field.get("name")): field for field in local_fields}

    augmented: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for raw_definition in object_definition:
        if not isinstance(raw_definition, dict):
            continue
        definition = dict(raw_definition)
        normalized_name = _lower_string(definition.get("name"))
        if normalized_name in local_by_name:
            definition.update(local_by_name[normalized_name])
        if normalized_name in aliases:
            definition.update(aliases[normalized_name])
        if normalized_name:
            seen_names.add(normalized_name)
        augmented.append(definition)

    for local_field in local_fields:
        normalized_name = _lower_string(local_field.get("name"))
        if normalized_name and normalized_name not in seen_names:
            augmented.append(dict(local_field))
            seen_names.add(normalized_name)

    return augmented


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
        "limit": _require_limit(limit, tool_name=tool_name),
        "offset": _require_offset(offset, tool_name=tool_name),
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
        object_definition = _augment_search_object_definition(
            object_type,
            [definition for definition in raw_object_definition if isinstance(definition, dict)],
        )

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

    resolved_sorting = _resolve_sorting_config(
        sort_field,
        sort_field_kind,
        sort_order,
        field_mappings=field_mappings,
        object_definition=object_definition,
        tool_name=tool_name,
    )
    if resolved_sorting is not None:
        search_input["sorting"] = resolved_sorting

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
        ("parent_account_id", "parentAccountId"),
        ("child_account_ids", "childAccountIds"),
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
        ("account_name", "accountName"),
    ],
    "opportunities": [
        ("id", "opportunityId"),
        ("display_name", "name"),
        ("name", "name"),
        ("stage_name", "stageName"),
        ("amount", "amount"),
        ("close_date", "closeDate"),
        ("account_id", "accountId"),
        ("account_name", "accountName"),
        ("is_closed", "isClosed"),
        ("is_won", "isWon"),
    ],
}

_COMMON_TAIL = [
    ("external_ids", "externalIds"),
    ("custom_fields", "customFields"),
    ("metrics", "metrics"),
    ("metrics_aggregated", "metricsAggregated"),
    ("initiatives", "initiatives"),
    ("engagement_scores", "engagementScores"),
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
    if isinstance(metadata, list):
        raw_options = metadata
    elif isinstance(metadata, dict):
        raw_options = metadata.get("options")
    else:
        return None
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


def _field_options_from_mapping(mapping: dict[str, Any]) -> list[dict[str, Any]] | None:
    options = mapping.get("options")
    field_source = options.get("fieldSource") if isinstance(options, dict) else None
    custom_field_data = field_source.get("customFieldData") if isinstance(field_source, dict) else None
    for source in (mapping.get("metadata"), options, field_source, custom_field_data):
        candidates = _field_options_from_metadata(source)
        if candidates is not None:
            return candidates
    return None


def _compact_field_mapping(mapping: dict[str, Any]) -> dict[str, Any]:
    readonly = mapping.get("readonly")
    is_metric = _is_metric_mapping(mapping)
    field_data: dict[str, Any] = {
        "id": mapping.get("id"),
        "name": mapping.get("name"),
        "label": mapping.get("label"),
        "type": mapping.get("type"),
        "category": mapping.get("category"),
        "readonly": readonly,
        "system_locked": mapping.get("systemLocked"),
        "field_storage": mapping.get("fieldStorage"),
        "snowflake_column_name": mapping.get("snowflakeColumnName"),
        "aggregate_children": mapping.get("aggregateChildren"),
        "is_metric": is_metric,
    }
    options = _field_options_from_mapping(mapping)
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
        options = _field_options_from_mapping(field_mapping)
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
        raise ToolError(
            f"No field mapping found for field_id `{normalized_id}`. "
            "field_id must be a mapping id from get_record_fields(); use field_name for field names.",
            tool_name=tool_name,
        )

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
    result = _find_in_list_by_name(field_mappings, field_name)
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


def _find_builtin_field_or_none(
    object_definition: list[dict[str, Any]],
    *,
    field_name: str,
) -> dict[str, Any] | None:
    return _find_in_list_by_name(object_definition, field_name)


def _builtin_search_name(field_definition: dict[str, Any] | None, fallback: str) -> str:
    if not isinstance(field_definition, dict):
        return fallback
    for key in ("searchName", "name"):
        value = field_definition.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return fallback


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
        if not mapping or not _is_metric_mapping(mapping):
            raise ToolError(
                f"Field `{normalized_field_name}` is not a metric field",
                tool_name=tool_name,
            )
        return str(mapping.get("name") or normalized_field_name), "metric", mapping

    if explicit_kind == "custom":
        if not mapping or _is_metric_mapping(mapping):
            raise ToolError(
                f"Field `{normalized_field_name}` is not a custom field",
                tool_name=tool_name,
            )
        return str(mapping.get("name") or normalized_field_name), "custom", mapping

    if explicit_kind == "builtin":
        return (
            _builtin_search_name(builtin_field, normalized_field_name),
            "builtin",
            builtin_field,
        )

    if builtin_field:
        return _builtin_search_name(builtin_field, normalized_field_name), "builtin", builtin_field

    if mapping:
        inferred_kind: FieldKind = "metric" if _is_metric_mapping(mapping) else "custom"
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
        ("parent_account_id", "parentAccountId"),
        ("child_account_ids", "childAccountIds"),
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
    ("metrics_aggregated", "metricsAggregated"),
    ("initiatives", "initiatives"),
    ("engagement_scores", "engagementScores"),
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
        "type": mapping.get("type"),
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
        "type": field_mapping.get("type") if isinstance(field_mapping, dict) else field_definition.get("type"),
        "category": field_mapping.get("category") if isinstance(field_mapping, dict) else None,
        "readonly": readonly,
        "system_locked": field_mapping.get("systemLocked") if isinstance(field_mapping, dict) else True,
        "aggregate_children": field_mapping.get("aggregateChildren") if isinstance(field_mapping, dict) else None,
        "metadata": field_mapping.get("metadata") if isinstance(field_mapping, dict) else None,
        "options": field_mapping.get("options") if isinstance(field_mapping, dict) else None,
        "permissions": field_mapping.get("permissions") if isinstance(field_mapping, dict) else None,
        "source_system": field_mapping.get("sourceSystem") if isinstance(field_mapping, dict) else None,
        "source_field_path": field_mapping.get("sourceFieldPath") if isinstance(field_mapping, dict) else None,
        "crm_api_field_name": field_mapping.get("crmApiFieldName") if isinstance(field_mapping, dict) else None,
        "kind": "builtin",
        "has_mapping": isinstance(field_mapping, dict),
        "field_options": _field_options_from_mapping(field_mapping) if isinstance(field_mapping, dict) else None,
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

        raise ToolError(
            f"No field mapping found for field_id `{normalized_id}`. "
            "field_id must be a mapping id from get_record_fields(); use field_name for field names.",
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
        if matching_mapping is None:
            raise ToolError(
                f"Builtin field `{normalized_name}` is not writable through update_record_field. "
                "Use a dedicated records write tool or a mapped field from get_record_fields().",
                tool_name=tool_name,
            )
        return _build_builtin_field_reference(builtin_field, matching_mapping)

    mapping = _find_field_mapping_or_none(field_mappings, field_name=normalized_name)
    if mapping is not None:
        return _build_mapping_field_reference(mapping)

    raise ToolError(
        f"No field mapping found for field_name `{field_name}`",
        tool_name=tool_name,
    )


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

    if field_reference.get("kind") == "builtin" and not field_reference.get("has_mapping"):
        raise ToolError(
            f"Builtin field `{field_name}` is not writable through update_record_field",
            tool_name=tool_name,
        )

    if field_reference.get("system_locked") is True and not (
        _field_reference_has_crm_mapping(field_reference) or _field_reference_explicitly_allows_write(field_reference)
    ):
        raise ToolError(
            f"System field `{field_name}` is not writable through update_record_field",
            tool_name=tool_name,
        )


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
    raw_value = _require_non_empty_string(value, field_name="value", tool_name=tool_name)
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

    normalized = raw_value.lower()
    value_by_lower = {key.lower(): value for key, value in value_by_exact.items()}
    label_by_lower = {key.lower(): value for key, value in label_by_exact.items()}
    if normalized in value_by_lower:
        return value_by_lower[normalized]
    if normalized in label_by_lower:
        return label_by_lower[normalized]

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


def _normalize_number_value(value: Any, field_name: Any, *, integer: bool, tool_name: str) -> str:
    if isinstance(value, bool) or value == "":
        raise ToolError(f"Value for `{field_name}` must be numeric", tool_name=tool_name)
    try:
        numeric_value = float(value)
    except (TypeError, ValueError) as exc:
        raise ToolError(f"Value for `{field_name}` must be numeric", tool_name=tool_name) from exc
    if integer and not numeric_value.is_integer():
        raise ToolError(f"Value for `{field_name}` must be an integer", tool_name=tool_name)
    return str(int(numeric_value)) if integer else str(value).strip()


def _normalize_boolean_value(value: Any, field_name: Any, *, tool_name: str) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    normalized = _require_non_empty_string(value, field_name="value", tool_name=tool_name).lower()
    if normalized in {"true", "1", "yes"}:
        return "true"
    if normalized in {"false", "0", "no"}:
        return "false"
    raise ToolError(f"Value for `{field_name}` must be true or false", tool_name=tool_name)


def _validate_temporal_value(value: str, field_name: Any, *, field_type: str, tool_name: str) -> str:
    try:
        if field_type == "date":
            date.fromisoformat(value)
        else:
            normalized = f"{value[:-1]}+00:00" if value.endswith(("Z", "z")) else value
            datetime.fromisoformat(normalized)
    except ValueError as exc:
        expected = "YYYY-MM-DD" if field_type == "date" else "an ISO datetime"
        raise ToolError(f"Value for `{field_name}` must be {expected}", tool_name=tool_name) from exc
    return value


def _normalize_update_value(value: Any, field_reference: dict[str, Any], *, tool_name: str) -> str | None:
    if value is None:
        return None

    field_name = field_reference.get("name")
    field_type = _field_type_name(field_reference)
    options = field_reference.get("field_options")

    multiselect_types = {"array", "multi_select", "multiselect", "multipicklist", "multiselect_list"}
    picklist_types = {"enum", "picklist", "select", "single_select", "dropdown"}
    numeric_types = {"currency", "decimal", "double", "float", "number", "percent"}
    integer_types = {"int", "integer"}
    boolean_types = {"bool", "boolean", "checkbox"}
    temporal_types = {"date", "datetime", "timestamp"}

    if field_type in multiselect_types:
        raw_values = _coerce_multiselect_values(value, tool_name=tool_name)
        if not isinstance(options, list) or len(options) == 0:
            normalized_values = [
                _require_non_empty_string(item, field_name="value[]", tool_name=tool_name) for item in raw_values
            ]
        else:
            normalized_values = [
                _coerce_picklist_option(item, options, field_name, tool_name=tool_name) for item in raw_values
            ]
        return json.dumps(normalized_values, separators=(",", ":"))

    if isinstance(value, list):
        raise ToolError(f"Field `{field_name}` does not accept multiple values", tool_name=tool_name)

    if (isinstance(options, list) and options) or field_type in picklist_types:
        if not isinstance(options, list) or len(options) == 0:
            return _require_non_empty_string(value, field_name="value", tool_name=tool_name)
        return _coerce_picklist_option(value, options, field_name, tool_name=tool_name)

    if field_type in numeric_types | integer_types:
        return _normalize_number_value(value, field_name, integer=field_type in integer_types, tool_name=tool_name)

    if field_type in boolean_types:
        return _normalize_boolean_value(value, field_name, tool_name=tool_name)

    normalized_value = str(value).strip() if not isinstance(value, str) else value.strip()
    if not normalized_value and field_type in temporal_types:
        raise ToolError(f"Use value=None to clear `{field_name}`", tool_name=tool_name)
    if field_type in temporal_types:
        return _validate_temporal_value(normalized_value, field_name, field_type=field_type, tool_name=tool_name)
    return normalized_value


async def _search_records_impl(
    *,
    query: str,
    objects: list[RecordObjectTypeInput],
    rep_ids: list[str] | None,
    limit: int,
    tool_name: str,
) -> dict[str, Any]:
    normalized_query = _require_non_empty_string(query, field_name="query", tool_name=tool_name)
    normalized_limit = _require_limit(limit, tool_name=tool_name, max_limit=50)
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
    normalized_limit = _require_limit(limit, tool_name=tool_name)
    normalized_offset = _require_offset(offset, tool_name=tool_name)
    result = await _search_object(
        object_type,
        query=query,
        rep_ids=rep_ids,
        field_filters=field_filters,
        sort_field=sort_field,
        sort_field_kind=sort_field_kind,
        sort_order=sort_order,
        limit=normalized_limit,
        offset=normalized_offset,
        tool_name=tool_name,
    )
    pagination = result["pagination"]
    total = pagination.get("total")
    count = len(result["records"])
    has_more = (
        isinstance(total, int)
        and isinstance(pagination.get("offset"), int)
        and isinstance(pagination.get("limit"), int)
        and pagination["offset"] + pagination["limit"] < total
    )
    return {
        "object_type": object_type,
        "records": result["records"],
        "count": count,
        "total": total,
        "hasMore": has_more,
        "pagination": pagination,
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


def _normalize_view_join(value: Any) -> str:
    if isinstance(value, str) and value.strip().lower() in {"and", "or"}:
        return value.strip().lower()
    return "and"


def _view_filters_have_grouped_or_logic(view_filters: Any) -> bool:
    if not isinstance(view_filters, dict):
        return False

    if _normalize_view_join(view_filters.get("join") or view_filters.get("joinMethod")) == "or":
        return True

    raw_filter_groups = view_filters.get("filterGroups")
    if isinstance(raw_filter_groups, list) and raw_filter_groups:
        return True

    raw_filters = view_filters.get("filters")
    if not isinstance(raw_filters, list):
        return False

    for raw_filter in raw_filters:
        if not isinstance(raw_filter, dict):
            continue
        if _normalize_view_join(raw_filter.get("join") or raw_filter.get("joinMethod")) == "or":
            return True
        nested_filters = raw_filter.get("filters")
        if isinstance(nested_filters, list):
            return True
    return False


def _compact_view_filter_leaf(filter_config: dict[str, Any]) -> dict[str, Any]:
    field = filter_config.get("field")
    field_data: dict[str, Any] = {}
    if isinstance(field, dict):
        for key in ("id", "name", "label"):
            value = field.get(key)
            if value is not None:
                field_data[key] = value

    leaf: dict[str, Any] = {
        "field": field_data or field,
        "comparison": filter_config.get("comparison"),
    }
    if "value" in filter_config:
        leaf["value"] = filter_config.get("value")
    if "value2" in filter_config:
        leaf["value2"] = filter_config.get("value2")
    summary = _summarize_view_filter(filter_config)
    if summary is not None:
        leaf["summary"] = summary
    return leaf


def _build_view_filter_group(raw_group: dict[str, Any], *, default_join: str = "and") -> dict[str, Any]:
    raw_join = raw_group.get("join") or raw_group.get("joinMethod") or raw_group.get("operator") or default_join
    filters: list[dict[str, Any]] = []
    for raw_filter in raw_group.get("filters") or []:
        if not isinstance(raw_filter, dict):
            continue
        nested_filters = raw_filter.get("filters")
        if isinstance(nested_filters, list):
            filters.append(_build_view_filter_group(raw_filter, default_join=_normalize_view_join(raw_join)))
        else:
            filters.append(_compact_view_filter_leaf(raw_filter))
    return {"join": _normalize_view_join(raw_join), "filters": filters}


def _build_view_filter_logic(view_filters: Any) -> dict[str, Any] | None:
    if not isinstance(view_filters, dict):
        return None

    raw_filter_groups = view_filters.get("filterGroups")
    if isinstance(raw_filter_groups, list) and raw_filter_groups:
        top_join = _normalize_view_join(
            view_filters.get("join") or view_filters.get("joinMethod") or view_filters.get("filterGroupsJoin")
        )
        return {
            "join": top_join,
            "groups": [
                _build_view_filter_group(raw_group) for raw_group in raw_filter_groups if isinstance(raw_group, dict)
            ],
        }

    raw_filters = view_filters.get("filters")
    if not isinstance(raw_filters, list):
        return None
    return _build_view_filter_group(view_filters)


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


def _view_date_value(value: Any) -> Any:
    if isinstance(value, dict) and "value" in value:
        return value.get("value")
    return value


def _days_from_date_preset(value: Any, *, prefix: str) -> int | None:
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        presets = {
            f"{prefix}_7_days": 7,
            f"{prefix}_30_days": 30,
            f"{prefix}_90_days": 90,
        }
        if normalized in presets:
            return presets[normalized]
        if normalized.endswith("_n_days"):
            return None
        match = re.fullmatch(rf"{re.escape(prefix)}_(\d+)_days", normalized)
        if match:
            return int(match.group(1))
    return None


def _view_date_filter_to_record_filters(
    field_name: str,
    filter_config: dict[str, Any],
) -> list[dict[str, Any]] | None:
    date_categories = {"past", "future", "absolute", "custom"}
    field = filter_config.get("field")
    field_type = field.get("type") if isinstance(field, dict) else None
    raw_type = filter_config.get("type")
    raw_comparison = filter_config.get("comparison")
    if isinstance(raw_type, str) and raw_type in date_categories and raw_type != field_type:
        category = raw_type
        sub_op = raw_comparison
    elif isinstance(raw_comparison, str) and raw_comparison in date_categories:
        category = raw_comparison
        sub_op = filter_config.get("subComparison", filter_config.get("sub_comparison"))
    else:
        return None

    value = _view_date_value(filter_config.get("value"))
    if sub_op is None and isinstance(value, str):
        sub_op = value
    if not isinstance(sub_op, str) or not sub_op.strip():
        return None
    sub_op = sub_op.strip().lower()

    base = {"field": field_name}
    if sub_op == "is_empty":
        return [{**base, "operator": "is_empty"}]
    if sub_op in {"any", "is_not_empty"}:
        return [{**base, "operator": "is_not_empty"}]

    if category == "past":
        days = _days_from_date_preset(value if sub_op == "last_n_days" else sub_op, prefix="last")
        if sub_op in {"more", "eq", "less", "last_n_days"} and days is None:
            days = _days_from_date_preset(value, prefix="last")
        if days is None:
            return None
        if sub_op == "more":
            return [{**base, "operator": "lt", "value": f"now-{days}d/d"}]
        if sub_op == "eq":
            return [
                {**base, "operator": "gte", "value": f"now-{days}d/d"},
                {**base, "operator": "lt", "value": f"now-{max(days - 1, 0)}d/d"},
            ]
        return [
            {**base, "operator": "gte", "value": f"now-{days}d/d"},
            {**base, "operator": "lte", "value": "now"},
        ]

    if category == "future":
        days = _days_from_date_preset(value if sub_op == "next_n_days" else sub_op, prefix="next")
        if sub_op in {"more", "eq", "less", "next_n_days"} and days is None:
            days = _days_from_date_preset(value, prefix="next")
        if days is None:
            return None
        if sub_op == "more":
            return [{**base, "operator": "gt", "value": f"now+{days}d/d"}]
        if sub_op == "eq":
            return [
                {**base, "operator": "gte", "value": f"now+{days}d/d"},
                {**base, "operator": "lt", "value": f"now+{days + 1}d/d"},
            ]
        return [
            {**base, "operator": "gte", "value": "now"},
            {**base, "operator": "lte", "value": f"now+{days}d/d"},
        ]

    if category == "absolute":
        date_value = _view_date_value(value)
        if date_value is None:
            return None
        if sub_op == "before":
            return [{**base, "operator": "lt", "value": date_value}]
        if sub_op == "after":
            return [{**base, "operator": "gt", "value": date_value}]
        if sub_op == "on_or_before":
            return [{**base, "operator": "lte", "value": date_value}]
        if sub_op == "on_or_after":
            return [{**base, "operator": "gte", "value": date_value}]
        if sub_op == "on":
            return [
                {**base, "operator": "gte", "value": date_value},
                {**base, "operator": "lte", "value": date_value},
            ]
    return None


def _translate_view_filter_to_record_filter(
    filter_config: dict[str, Any],
) -> tuple[dict[str, Any] | list[dict[str, Any]] | None, str | None]:
    field = filter_config.get("field")
    if not isinstance(field, dict):
        return None, None

    field_name = field.get("name") or field.get("id")
    if not isinstance(field_name, str) or not field_name.strip():
        return None, _summarize_view_filter(filter_config)

    comparison = filter_config.get("comparison")
    translated: dict[str, Any] = {"field": field_name.strip()}

    date_filters = _view_date_filter_to_record_filters(field_name.strip(), filter_config)
    if date_filters is not None:
        return date_filters, None

    if comparison == "any":
        translated["operator"] = "is_not_empty"
        return translated, None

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

    if _view_filters_have_grouped_or_logic(view_filters):
        unsupported_filters.append(
            "Saved view contains grouped or OR filters; list_records_input omits filters to avoid changing semantics."
        )
    else:
        for filter_config in _extract_view_filters(view_filters):
            translated_filter, unsupported_filter = _translate_view_filter_to_record_filter(filter_config)
            if translated_filter is not None:
                if isinstance(translated_filter, list):
                    translated_filters.extend(translated_filter)
                else:
                    translated_filters.append(translated_filter)
            elif unsupported_filter is not None:
                unsupported_filters.append(unsupported_filter)

    if translated_filters:
        list_records_input["field_filters"] = translated_filters

    if isinstance(view_filters, dict):
        sorting = view_filters.get("sorting")
        if isinstance(sorting, dict):
            sort_field = sorting.get("field")
            sort_order = sorting.get("order")
            if not isinstance(sort_field, str) or not sort_field.strip():
                sort_items = [
                    (field_name, order)
                    for field_name, order in sorting.items()
                    if field_name != "viewType" and isinstance(order, str) and order.strip().lower() in {"asc", "desc"}
                ]
                if sort_items:
                    sort_field, sort_order = sort_items[0]
            if isinstance(sort_field, str) and sort_field.strip():
                list_records_input["sort_field"] = sort_field.strip()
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
    limit: RecordSearchLimit = 10,
) -> dict[str, Any]:
    """
    Search across warehouse-backed account, opportunity, and contact records.

    Args:
        query: Fuzzy name search string (e.g. "Acme", "John").
        objects: Object types to search. Use ["accounts"] for account
            lookups, or multiple types when the category is unknown.
        rep_ids: Scope to records owned by these reps.
            Pass ["self"] for the current user.
        limit: Max records to return across all requested object types (1-50).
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
    limit: RecordPageLimit = 25,
    offset: RecordOffset = 0,
) -> AwaitableToolStream:
    """
    Search or filter records for one object type.

    Args:
        object_type: Record type to query.
        query: Fuzzy name search string to filter records by display name.
        rep_ids: Scope to records owned by these reps. Pass ["self"] for the current user.
        field_filters: Filter objects. Operators: eq, neq, gt, gte,
            lt, lte, contains, not_contains, starts_with, ends_with,
            in, not_in. `field` may be a field name, field ID, or
            `{name, id}` object. Set field_kind to "custom" or "metric"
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

    Args:
        object_type: Record type whose field catalog should be loaded.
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
    """
    Load one record detail payload by object type and record ID.

    Args:
        object_type: Record type to load.
        record_id: Warehouse record ID from search_records or list_records.
    """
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
    """
    List saved records views and return compact view summaries.

    Args:
        object_type: Optional record type filter. Omit to list views across all record types.
    """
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
    object_type: RecordObjectTypeInput,
    record_id: str,
    field_name: str | None = None,
    field_id: str | None = None,
    limit: RecordPageLimit = 20,
    offset: RecordOffset = 0,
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
        limit: Max evidence items to return (1-100).
        offset: Pagination offset (0-10000).
        thread_id: Narrow results to a specific email thread.
        meeting_uuid: Narrow results to a specific meeting.
    """
    normalized_object_type = _normalize_object_type(object_type, tool_name="record_metric_drilldown")
    normalized_record_id = _require_non_empty_string(
        record_id, field_name="record_id", tool_name="record_metric_drilldown"
    )
    normalized_limit = _require_limit(limit, tool_name="record_metric_drilldown", max_limit=100)
    normalized_offset = _require_offset(offset, tool_name="record_metric_drilldown")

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
    object_type: RecordObjectTypeInput,
    record_id: str,
    value: str | int | float | bool | list[str] | None,
    field_name: str | None = None,
    field_id: str | None = None,
) -> dict[str, Any]:
    """
    Update a mapped field by field_name or field_id.

    Args:
        object_type: Record type.
        record_id: Record to update.
        value: New field value. Pass None to explicitly clear the field.
        field_name: Field to update by name. Use values from get_record_fields. Provide field_name or field_id.
        field_id: Field to update by ID. Use IDs from get_record_fields. Provide field_name or field_id.
    """
    normalized_object_type = _normalize_object_type(object_type, tool_name="update_record_field")
    normalized_record_id = _require_non_empty_string(record_id, field_name="record_id", tool_name="update_record_field")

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
    _validate_update_field_reference(field_reference, tool_name="update_record_field")
    normalized_value = _normalize_update_value(value, field_reference, tool_name="update_record_field")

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
    require_approval=True,
)
async def update_account_owner(account_id: str, owner_user_id: str) -> dict[str, Any]:
    """
    Update an account owner.

    Args:
        account_id: Account ID from search_records, list_records, or get_record.
        owner_user_id: Syncly userId. Use resolve_users first when starting from a name or email.
    """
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
    require_approval=True,
)
async def create_contact(
    first_name: str,
    last_name: str,
    email: str,
    record_id: str | None = None,
    meeting_uuid: str | None = None,
) -> dict[str, Any]:
    """
    Create a new contact.

    Args:
        first_name: Contact first name.
        last_name: Contact last name.
        email: Contact email address.
        record_id: Optional account or related record ID to associate with the new contact.
        meeting_uuid: Optional meeting UUID to link the new contact to a meeting context.
    """
    input_payload: dict[str, Any] = {
        "firstName": _require_non_empty_string(first_name, field_name="first_name", tool_name="create_contact"),
        "lastName": _require_non_empty_string(last_name, field_name="last_name", tool_name="create_contact"),
        "email": _validate_email(email, field_name="email", tool_name="create_contact"),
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
    object_type: RecordObjectTypeInput,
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
    normalized_object_type = _normalize_object_type(object_type, tool_name="describe_picklist")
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
CUSTOM_OBJECT_FILTER_NO_VALUE_OPERATORS = frozenset({"any", "empty", "is_true", "is_false"})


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
            f"Unsupported custom object filter operator `{operator}`",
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
            raise ToolError(f"Unknown custom object filter field `{field_id}`", tool_name=tool_name)
        operator = _validate_custom_filter_operator(node, tool_name=tool_name)
        _validate_custom_filter_values(node, operator=operator, tool_name=tool_name)
        return {**node, "operator": operator}

    normalized = build_node(filters)
    if "filters" not in normalized:
        return {"join": "and", "filters": [normalized]}
    return normalized


CUSTOM_OBJECT_SORTING_KEYS = frozenset({"field", "order"})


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
            Field ids come from list_custom_object_schemas. Raw Elasticsearch DSL is not accepted.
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
