from __future__ import annotations

from typing import Any, Literal, TypeAlias, cast, get_args

from pydantic import BaseModel, ConfigDict, Field

from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.utils.graphql_helper import execute_graphql, extract_graphql_payload
from framework.utils.validation import (
    validate_exact_string,
    validate_non_empty_string,
)
from tools._record_metadata import find_field_mapping_or_none, find_in_list_by_name, load_record_metadata
from tools.records.field_mapping import (
    FieldKind,
    RecordObjectType,
    SortOrder,
    _custom_field_value_path,
    _initiative_path,
    _is_churn_likelihood_mapping,
    _is_initiative_mapping,
    _is_metric_mapping,
    _is_score_mapping,
    _lower_string,
    _metric_sorting_config,
    _metric_value_path,
    _require_limit,
    _require_offset,
    _score_path,
    _validate_optional_field_kind,
    _validate_rep_ids,
)
from tools.records.queries import (
    DETAIL_ID_VARIABLE_BY_OBJECT,
    DETAIL_OPERATION_BY_OBJECT,
    DETAIL_PAYLOAD_KEY_BY_OBJECT,
    DETAIL_QUERY_BY_OBJECT,
    SEARCH_OPERATION_BY_OBJECT,
    SEARCH_PAYLOAD_KEY_BY_OBJECT,
    SEARCH_QUERY_BY_OBJECT,
)

logger = get_logger()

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
        {"name": "createdAt", "label": "Created At", "type": "datetime"},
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
        {"name": "createdAt", "label": "Created At", "type": "datetime"},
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
        {"name": "createdAt", "label": "Created At", "type": "datetime"},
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

RecordFieldFilterOperator = Literal[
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

RecordFieldFilterField: TypeAlias = str | int | dict[str, str | int]


class RecordFieldFilter(BaseModel):
    """Structured list_records field filter exposed in the tool schema."""

    model_config = ConfigDict(extra="forbid")

    field: RecordFieldFilterField = Field(
        description="Field name, field id, or {name, id} object from get_record_fields.",
    )
    operator: RecordFieldFilterOperator = Field(
        description=(
            "Filter operator: eq, neq, gt, gte, lt, lte, contains, not_contains, starts_with, "
            "ends_with, in, not_in, between, is, is_not, is_empty, or is_not_empty."
        ),
    )
    value: Any = Field(
        default=None,
        description=(
            "Filter value. Required except for is_empty and is_not_empty. For in/not_in, pass a non-empty list."
        ),
    )
    value2: Any = Field(default=None, description="Upper-bound value required for between filters.")
    field_kind: FieldKind | None = Field(
        default=None,
        description="Set to custom or metric for non-builtin fields when you already know the kind.",
    )


FIELD_FILTER_OPERATORS = frozenset(get_args(RecordFieldFilterOperator))

FIELD_FILTER_KEYS = frozenset({"field", "field_kind", "operator", "value", "value2"})

FIELD_FILTER_VALID_OPERATORS_MESSAGE = ", ".join(sorted(FIELD_FILTER_OPERATORS))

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
    ("created_at", "createdAt"),
    ("updated_at", "updatedAt"),
]


def _search_builtin_name_aliases(object_type: RecordObjectType) -> dict[str, str]:
    aliases = {
        alias: target
        for alias, target in [*_SEARCH_FIELDS[object_type], *_COMMON_TAIL]
        if isinstance(target, str) and target
    }
    aliases["createddate"] = "createdAt"
    aliases["lastmodifieddate"] = "updatedAt"
    if object_type == "accounts":
        aliases["name"] = "accountName"
    return aliases


_DETAIL_FIELDS: dict[RecordObjectType, list[tuple[str, str, str]]] = {
    "accounts": [
        ("id", "accountId", "accountId"),
        ("name", "accountName", "accountName"),
        ("domain", "website", "website"),
        ("revenue", "revenue", "revenue"),
        ("health_flag", "healthFlag", "healthFlag"),
        ("customer_start_date", "customerStartDate", "customerStartDate"),
        ("renewal_date", "renewalDate", "renewalDate"),
        ("owner_user_ids", "ownerUserIds", "ownerUserIds"),
        ("parent_account_id", "parentAccountId", "parentAccountId"),
        ("child_account_ids", "childAccountIds", "childAccountIds"),
    ],
    "contacts": [
        ("id", "id", "contactId"),
        ("first_name", "firstName", "firstName"),
        ("last_name", "lastName", "lastName"),
        ("email", "email", "email"),
        ("title", "title", "title"),
        ("phone", "phone", "phone"),
        ("account_id", "accountId", "accountId"),
    ],
    "opportunities": [
        ("id", "id", "opportunityId"),
        ("name", "name", "opportunityName"),
        ("stage_name", "stageName", "stageName"),
        ("amount", "amount", "amount"),
        ("close_date", "closeDate", "closeDate"),
        ("account_id", "accountId", "accountId"),
        ("is_closed", "isClosed", "isClosed"),
        ("is_won", "isWon", "isWon"),
    ],
}

_COMMON_DETAIL_TAIL = [
    ("source_record", "sourceRecord"),
    ("custom_fields", "customFields"),
    ("custom_fields_by_id", "customFieldsById"),
    ("metrics", "metrics"),
    ("metrics_aggregated", "metricsAggregated"),
    ("initiatives", "initiatives"),
    ("engagement_scores", "engagementScores"),
    ("external_ids", "externalIds"),
    ("created_at", "createdAt"),
    ("updated_at", "updatedAt"),
]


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


def _field_name_from_filter(raw_filter: dict[str, Any], *, tool_name: str) -> str:
    raw_field = raw_filter.get("field")

    if isinstance(raw_field, dict):
        for key in ("name", "id"):
            value = raw_field.get(key)
            if isinstance(value, str):
                return validate_exact_string(value, field_name=f"field.{key}", tool_name=tool_name)
            if isinstance(value, int):
                return str(value)
        raise ToolError("field must include a name or id", tool_name=tool_name)

    if isinstance(raw_field, int):
        return str(raw_field)
    return validate_exact_string(raw_field, field_name="field", tool_name=tool_name)


def _field_kind_from_filter(raw_filter: dict[str, Any]) -> Any:
    return raw_filter.get("field_kind")


def _field_filter_to_dict(raw_filter: Any) -> Any:
    if isinstance(raw_filter, RecordFieldFilter):
        return raw_filter.model_dump(exclude_none=True)
    return raw_filter


def _validate_filter_operator(raw_filter: dict[str, Any], *, tool_name: str) -> str:
    operator = validate_exact_string(raw_filter.get("operator"), field_name="operator", tool_name=tool_name)
    if operator not in FIELD_FILTER_OPERATORS:
        raise ToolError(
            f"Unsupported filter operator: {operator}. Valid operators: {FIELD_FILTER_VALID_OPERATORS_MESSAGE}",
            tool_name=tool_name,
        )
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
    raw_filter: RecordFieldFilter | dict[str, Any],
    *,
    object_type: RecordObjectType,
    field_mappings: list[dict[str, Any]],
    object_definition: list[dict[str, Any]],
    tool_name: str,
) -> dict[str, Any]:
    raw_filter = _field_filter_to_dict(raw_filter)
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
        object_type=object_type,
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
        text_value = validate_non_empty_string(value, field_name="value", tool_name=tool_name)
        return {
            "wildcard": {
                path: {
                    "value": f"*{text_value}*",
                    "case_insensitive": True,
                }
            }
        }

    if operator == "not_contains":
        text_value = validate_non_empty_string(value, field_name="value", tool_name=tool_name)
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
        text_value = validate_non_empty_string(value, field_name="value", tool_name=tool_name)
        return {
            "wildcard": {
                path: {
                    "value": f"{text_value}*",
                    "case_insensitive": True,
                }
            }
        }

    if operator == "ends_with":
        text_value = validate_non_empty_string(value, field_name="value", tool_name=tool_name)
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
        f"Unsupported filter operator: {operator}. Valid operators: {FIELD_FILTER_VALID_OPERATORS_MESSAGE}",
        tool_name=tool_name,
    )


def _resolve_sorting_config(
    sort_field: str | None,
    sort_field_kind: str | None,
    sort_order: str | None,
    *,
    object_type: RecordObjectType,
    field_mappings: list[dict[str, Any]],
    object_definition: list[dict[str, Any]],
    tool_name: str,
) -> dict[str, Any] | None:
    if sort_field is None:
        return None

    order = _validate_sort_order(sort_order, tool_name=tool_name)
    resolved_field_name, field_kind, field_metadata = _resolve_search_field(
        sort_field,
        sort_field_kind,
        object_type=object_type,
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


def _validate_sort_order(sort_order: str | None, *, tool_name: str) -> SortOrder:
    if sort_order is None:
        return "asc"
    raw_value = validate_exact_string(sort_order, field_name="sort_order", tool_name=tool_name)
    if raw_value not in {"asc", "desc"}:
        raise ToolError(
            "sort_order must be 'asc' or 'desc'",
            tool_name=tool_name,
        )
    return cast(SortOrder, raw_value)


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
        lookup_name = _lower_string(definition.get("name"))
        if lookup_name in local_by_name:
            definition.update(local_by_name[lookup_name])
        if lookup_name in aliases:
            definition.update(aliases[lookup_name])
        if lookup_name:
            seen_names.add(lookup_name)
        augmented.append(definition)

    for local_field in local_fields:
        lookup_name = _lower_string(local_field.get("name"))
        if lookup_name and lookup_name not in seen_names:
            augmented.append(dict(local_field))
            seen_names.add(lookup_name)

    return augmented


async def _build_search_input(
    object_type: RecordObjectType,
    *,
    query: str | None,
    rep_ids: list[str] | None,
    field_filters: list[RecordFieldFilter | dict[str, Any]] | None,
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
        search_input["query"] = validate_non_empty_string(query, field_name="query", tool_name=tool_name)

    rep_ids = _validate_rep_ids(rep_ids, tool_name=tool_name)
    if rep_ids is not None:
        search_input["repIds"] = rep_ids

    if field_filters is not None or sort_field is not None:
        raw_field_mappings, raw_object_definition = await load_record_metadata(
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
                object_type=object_type,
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
        object_type=object_type,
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
    field_filters: list[RecordFieldFilter | dict[str, Any]] | None,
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


def _find_builtin_field_or_none(
    object_definition: list[dict[str, Any]],
    *,
    field_name: str,
) -> dict[str, Any] | None:
    return find_in_list_by_name(object_definition, field_name)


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
    object_type: RecordObjectType,
    field_mappings: list[dict[str, Any]],
    object_definition: list[dict[str, Any]],
    tool_name: str,
) -> tuple[str, FieldKind, dict[str, Any] | None]:
    field_name = validate_exact_string(field_name, field_name="field_name", tool_name=tool_name)
    explicit_kind = _validate_optional_field_kind(field_kind, tool_name=tool_name)

    mapping = find_field_mapping_or_none(field_mappings, field_name=field_name)
    builtin_field = _find_builtin_field_or_none(object_definition, field_name=field_name)
    if builtin_field is None:
        alias_target = _search_builtin_name_aliases(object_type).get(field_name.lower())
        if alias_target:
            builtin_field = _find_builtin_field_or_none(object_definition, field_name=alias_target)

    if explicit_kind == "metric":
        if not mapping or not _is_metric_mapping(mapping):
            raise ToolError(
                f"Field `{field_name}` is not a metric field",
                tool_name=tool_name,
            )
        return str(mapping.get("name") or field_name), "metric", mapping

    if explicit_kind == "custom":
        if not mapping or _is_metric_mapping(mapping):
            raise ToolError(
                f"Field `{field_name}` is not a custom field",
                tool_name=tool_name,
            )
        return str(mapping.get("name") or field_name), "custom", mapping

    if explicit_kind == "builtin":
        return (
            _builtin_search_name(builtin_field, field_name),
            "builtin",
            builtin_field,
        )

    if builtin_field:
        return _builtin_search_name(builtin_field, field_name), "builtin", builtin_field

    if mapping:
        inferred_kind: FieldKind = "metric" if _is_metric_mapping(mapping) else "custom"
        return str(mapping.get("name") or field_name), inferred_kind, mapping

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
            "field_name": field_name,
            "tool_name": tool_name,
            "field_mapping_count": len(field_mappings),
            "field_mapping_names": mapping_names[:10],
            "object_definition_count": len(object_definition),
            "object_definition_names": builtin_names[:10],
        },
    )

    raise ToolError(
        f"No API field metadata found for `{field_name}`. "
        "Use get_record_fields() to inspect valid fields or pass field_kind explicitly.",
        tool_name=tool_name,
    )


def _compact_detail_record(
    object_type: RecordObjectType,
    detail: dict[str, Any],
    *,
    include_source_record: bool = False,
) -> dict[str, Any]:
    out: dict[str, Any] = {"object_type": object_type}
    field_values: dict[str, Any] = {}
    for out_key, src_key, field_name in _DETAIL_FIELDS[object_type]:
        if src_key in detail:
            val = detail[src_key]
            field_values[field_name] = val
        elif out_key == "id":
            val = detail.get(DETAIL_ID_VARIABLE_BY_OBJECT[object_type])
            if val is not None:
                field_values[field_name] = val
        else:
            val = None
        if val is not None:
            out[out_key] = val
    for out_key, src_key in _COMMON_DETAIL_TAIL:
        if out_key == "source_record" and not include_source_record:
            continue
        val = detail.get(src_key)
        if val is not None:
            out[out_key] = val
    custom_fields_by_id = detail.get("customFieldsById")
    if not isinstance(custom_fields_by_id, dict):
        raise ToolError(
            "get_record received invalid customFieldsById", tool_name="get_record", error_type="INVALID_RESULT"
        )

    field_values_by_id: dict[str, Any] = {}
    fields_by_name: dict[str, list[tuple[str, Any]]] = {}
    for raw_field_id, raw_field in custom_fields_by_id.items():
        field_id = validate_exact_string(raw_field_id, field_name="customFieldsById key", tool_name="get_record")
        entries = raw_field if isinstance(raw_field, list) else [raw_field]
        if not entries or any(not isinstance(entry, dict) for entry in entries):
            raise ToolError(
                f"get_record received invalid custom field ID `{field_id}`",
                tool_name="get_record",
                error_type="INVALID_RESULT",
            )

        names: set[str] = set()
        values: list[Any] = []
        for entry in entries:
            entry_field_id = validate_exact_string(
                entry.get("fieldId"), field_name=f"customFieldsById.{field_id}.fieldId", tool_name="get_record"
            )
            if entry_field_id != field_id or "value" not in entry:
                raise ToolError(
                    f"get_record received invalid custom field ID `{field_id}`",
                    tool_name="get_record",
                    error_type="INVALID_RESULT",
                )
            names.add(
                validate_exact_string(
                    entry.get("name"), field_name=f"customFieldsById.{field_id}.name", tool_name="get_record"
                )
            )
            values.append(entry["value"])
        if len(names) != 1:
            raise ToolError(
                f"get_record received inconsistent names for custom field ID `{field_id}`",
                tool_name="get_record",
                error_type="INVALID_RESULT",
            )

        field_name = names.pop()
        field_value = values if isinstance(raw_field, list) else values[0]
        field_values_by_id[field_id] = field_value
        fields_by_name.setdefault(field_name, []).append((field_id, field_value))

    field_ids_by_name = {
        field_name: [field_id for field_id, _ in fields] for field_name, fields in fields_by_name.items()
    }
    for field_name, fields in fields_by_name.items():
        if len(fields) == 1 and field_name not in field_values:
            field_values[field_name] = fields[0][1]

    out["field_values"] = field_values
    out["field_values_by_id"] = field_values_by_id
    out["field_ids_by_name"] = field_ids_by_name
    return out


async def _get_record_detail(
    object_type: RecordObjectType,
    record_id: str,
    *,
    tool_name: str,
) -> dict[str, Any]:
    record_id = validate_exact_string(record_id, field_name="record_id", tool_name=tool_name)
    variable_name = DETAIL_ID_VARIABLE_BY_OBJECT[object_type]
    response = await execute_graphql(
        DETAIL_OPERATION_BY_OBJECT[object_type],
        DETAIL_QUERY_BY_OBJECT[object_type],
        {variable_name: record_id},
        tool_name=tool_name,
    )
    detail = extract_graphql_payload(
        response,
        DETAIL_PAYLOAD_KEY_BY_OBJECT[object_type],
        tool_name=tool_name,
    )
    if detail is None:
        raise ToolError(
            f"No {object_type[:-1]} found for id `{record_id}`",
            tool_name=tool_name,
        )
    if not isinstance(detail, dict):
        raise ToolError(
            f"Expected {DETAIL_PAYLOAD_KEY_BY_OBJECT[object_type]} to be an object",
            tool_name=tool_name,
        )
    return _compact_detail_record(object_type, detail, include_source_record=True)


async def _list_records_impl(
    object_type: RecordObjectType,
    *,
    query: str | None,
    rep_ids: list[str] | None,
    field_filters: list[RecordFieldFilter | dict[str, Any]] | None,
    sort_field: str | None,
    sort_field_kind: str | None,
    sort_order: str | None,
    limit: int,
    offset: int,
    tool_name: str,
) -> dict[str, Any]:
    limit = _require_limit(limit, tool_name=tool_name)
    offset = _require_offset(offset, tool_name=tool_name)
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
        "has_more": has_more,
        "pagination": pagination,
    }
