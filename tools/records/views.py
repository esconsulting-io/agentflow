from __future__ import annotations

import re
from typing import Any

from tools.records.field_mapping import RecordObjectType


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
