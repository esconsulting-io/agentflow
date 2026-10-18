"""Validated JSON-scalar filter semantics shared by memory and PostgreSQL retrieval.

Equality preserves JSON types (Booleans differ from numbers). Missing keys never
match value conditions; JSON null is a present value. Membership compares whole
values, without array-element matching. Ranges compare numbers numerically and
strings lexically, including canonical ISO calendar dates. No date truncation or
numeric-string coercion is implicit. Keys are bound as values, including names
with spaces or punctuation, and refer to exact stored keys;
``date``, ``created_date``, and ``modified_date`` are independent fields.
The projected ``document_id`` is the stored source identity, so SQL predicates
use its authoritative column rather than a possibly stale JSON metadata copy.
"""

from decimal import Decimal
import json
import math
import operator
from typing import Any


def is_metadata_filter_field(field: Any) -> bool:
    """Keys are exact JSON names; dollar prefixes belong to the filter DSL."""
    return isinstance(field, str) and not field.startswith("$") and "\x00" not in field


def metadata_field_sql(field: str, params: list[Any], *, start_param: int = 1) -> tuple[str, str, str]:
    """Return JSON value, text value and null-safe presence for one projected key.

    The same projection owns sorting and filtering. Nested custom keys override
    flat metadata, while persisted source columns retain their authority.
    """
    if not is_metadata_filter_field(field):
        raise ValueError(f"Invalid metadata filter field {field!r}")
    if field in {"document_id", "s3_key"}:
        return f"to_jsonb({field})", field, f"{field} IS NOT NULL"
    params.append(field)
    key = f"${start_param + len(params) - 1}::text"
    custom_present = (
        f"COALESCE((jsonb_typeof(chunk_metadata->'custom') = 'object' AND (chunk_metadata->'custom') ? {key}), FALSE)"
    )
    value = f"(CASE WHEN {custom_present} THEN chunk_metadata->'custom'->{key} ELSE chunk_metadata->{key} END)"
    present = f"COALESCE((chunk_metadata ? {key} OR {custom_present}), FALSE)"
    if field in {"source_file", "chunk_index"}:
        value = f"COALESCE(to_jsonb({field}), {value})"
        present = f"({field} IS NOT NULL OR {present})"
    return value, f"({value} #>> '{{}}')", present


_RANGE_OPS = {
    "$gte": (">=", operator.ge),
    "$lte": ("<=", operator.le),
    "$gt": (">", operator.gt),
    "$lt": ("<", operator.lt),
}


def _scalar_type(value: Any) -> str | None:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "string"
    return None


def _validate_scalar(value: Any) -> None:
    if _scalar_type(value) is None:
        raise ValueError("metadata filter values must be JSON scalars")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("metadata filter numbers must be finite")


def _validate_list(value: Any) -> None:
    if not isinstance(value, list):
        raise ValueError("metadata filter membership expects a list")
    if len(value) > 100:
        raise ValueError("metadata_filters lists cannot exceed 100 items")
    for item in value:
        _validate_scalar(item)


def validate_metadata_filters(filters: Any, *, depth: int = 0) -> None:
    """Reject malformed DSL trees at the API and direct framework boundaries."""
    if depth > 8:
        raise ValueError("metadata_filters nesting cannot exceed 8 levels")
    if not isinstance(filters, dict):
        raise ValueError("metadata_filters must be a dict")
    for field, condition in filters.items():
        if field in ("$and", "$or"):
            if not isinstance(condition, list):
                raise ValueError(f"metadata filter operator {field} expects a list")
            if len(condition) > 100:
                raise ValueError("metadata_filters lists cannot exceed 100 items")
            for child in condition:
                validate_metadata_filters(child, depth=depth + 1)
        elif field == "$not":
            validate_metadata_filters(condition, depth=depth + 1)
        else:
            if not is_metadata_filter_field(field):
                if isinstance(field, str) and field.startswith("$"):
                    raise ValueError(f"Unsupported metadata filter operator {field!r}")
                raise ValueError(f"Invalid metadata filter field {field!r}: expected a JSON key without NUL")
            if isinstance(condition, list):
                _validate_list(condition)
            elif isinstance(condition, dict):
                if not condition:
                    raise ValueError("metadata filter operator conditions cannot be empty")
                for op, target in condition.items():
                    if op in ("$in", "$nin"):
                        _validate_list(target)
                    elif op == "$exists":
                        if not isinstance(target, bool):
                            raise ValueError("$exists expects a bool")
                    elif op in _RANGE_OPS:
                        _validate_scalar(target)
                        if _scalar_type(target) not in ("number", "string"):
                            raise ValueError(f"{op} expects a number or string")
                    elif op in ("$eq", "$ne"):
                        _validate_scalar(target)
                    else:
                        raise ValueError(f"Unsupported metadata filter operator {op!r}")
            else:
                _validate_scalar(condition)


def _equal(value: Any, target: Any) -> bool:
    if _scalar_type(value) != _scalar_type(target):
        return False
    if _scalar_type(value) == "number":
        # JSON serializes decimal renderings, not Python's binary float value.
        return Decimal(str(value)) == Decimal(str(target))
    return value == target


def _value_matches(value: Any, condition: Any) -> bool:
    if isinstance(condition, list):
        return any(_equal(value, target) for target in condition)
    if not isinstance(condition, dict):
        return _equal(value, condition)
    for op, target in condition.items():
        if op in _RANGE_OPS:
            if _scalar_type(value) != _scalar_type(target):
                return False
            left, right = value, target
            if _scalar_type(value) == "number":
                left, right = Decimal(str(value)), Decimal(str(target))
            if not _RANGE_OPS[op][1](left, right):
                return False
        elif (
            op == "$eq"
            and not _equal(value, target)
            or op == "$ne"
            and _equal(value, target)
            or op == "$in"
            and not _value_matches(value, target)
            or op == "$nin"
            and _value_matches(value, target)
        ):
            return False
    return True


def _field_matches(metadata: dict[str, Any], field: str, condition: Any) -> bool:
    if isinstance(condition, dict) and "$exists" in condition:
        if (field in metadata) != condition["$exists"]:
            return False
        condition = {op: target for op, target in condition.items() if op != "$exists"}
        if not condition:
            return True
    return field in metadata and _value_matches(metadata[field], condition)


def matches_metadata_filters(metadata: dict[str, Any], filters: dict[str, Any]) -> bool:
    """Evaluate an already validated filter against one metadata object."""
    for field, condition in filters.items():
        if field == "$and":
            matched = all(matches_metadata_filters(metadata, child) for child in condition)
        elif field == "$or":
            matched = any(matches_metadata_filters(metadata, child) for child in condition)
        elif field == "$not":
            matched = not matches_metadata_filters(metadata, condition)
        else:
            matched = _field_matches(metadata, field, condition)
        if not matched:
            return False
    return True


def compile_metadata_filters(filters: dict[str, Any] | None, *, start_param: int = 1) -> tuple[str, list[Any]]:
    """Compile validated scalar predicates before SQL ranking and LIMIT."""
    if filters is None:
        return "", []
    validate_metadata_filters(filters)
    if not filters:
        return "", []
    params: list[Any] = []

    def bind(value: Any) -> str:
        params.append(json.dumps(value, allow_nan=False))
        return f"${start_param + len(params) - 1}::jsonb"

    def value_clause(field: str, condition: Any, left: str, text_left: str) -> str:
        if not isinstance(condition, dict):
            condition = {"$in": condition} if isinstance(condition, list) else {"$eq": condition}
        parts = []
        for op, target in condition.items():
            if op in _RANGE_OPS:
                comparator = _RANGE_OPS[op][0]
                bound = bind(target)
                kind = _scalar_type(target)
                comparison = (
                    f'{text_left} COLLATE "C" {comparator} ({bound} #>> \'{{}}\') COLLATE "C"'
                    if kind == "string"
                    else f"{left} {comparator} {bound}"
                )
                parts.append(f"COALESCE((jsonb_typeof({left}) = '{kind}' AND {comparison}), FALSE)")
            elif op in ("$eq", "$ne"):
                bound = bind(target)
                comparator = "=" if op == "$eq" else "!="
                comparison = (
                    f"document_id {comparator} ({bound} #>> '{{}}')"
                    if field == "document_id" and isinstance(target, str)
                    else f"{left} {comparator} {bound}"
                )
                parts.append(f"COALESCE({comparison}, FALSE)")
            elif op in ("$in", "$nin"):
                if target:
                    placeholders = ", ".join(bind(item) for item in target)
                    parts.append(f"COALESCE({left} {'IN' if op == '$in' else 'NOT IN'} ({placeholders}), FALSE)")
                else:
                    parts.append("FALSE" if op == "$in" else f"{left} IS NOT NULL")
        return "(" + " AND ".join(parts) + ")"

    def field_clause(field: str, condition: Any) -> str:
        if condition == [] or isinstance(condition, dict) and condition.get("$in") == []:
            return "FALSE"
        left, text_left, presence = metadata_field_sql(field, params, start_param=start_param)
        parts = []
        if isinstance(condition, dict) and "$exists" in condition:
            parts.append(presence if condition["$exists"] else f"NOT {presence}")
            condition = {op: target for op, target in condition.items() if op != "$exists"}
            if not condition:
                return parts[0]
        parts.append(value_clause(field, condition, left, text_left))
        return "(" + " AND ".join(parts) + ")"

    def node_clause(node: dict[str, Any]) -> str:
        parts = []
        for field, condition in node.items():
            if field in ("$and", "$or"):
                children = [node_clause(child) for child in condition]
                parts.append(
                    "(" + (" AND " if field == "$and" else " OR ").join(children) + ")"
                    if children
                    else "TRUE"
                    if field == "$and"
                    else "FALSE"
                )
            elif field == "$not":
                parts.append(f"NOT ({node_clause(condition)})")
            else:
                parts.append(field_clause(field, condition))
        return "(" + " AND ".join(parts) + ")" if parts else "TRUE"

    return node_clause(filters), params
