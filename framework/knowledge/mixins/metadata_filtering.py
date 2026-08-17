"""
Metadata filtering for vector search results.

Semantics (kept identical to the SQL push-down path in
``framework/knowledge/vectordb/pgvector_db.py`` so results are the same
regardless of which engine runs the filter):
- Scalar conditions are exact-equality (`{field: "x"}` matches iff the value
  equals `"x"` exactly), matching the SQL `->>'field' = $n` semantics.
- A list condition is membership (`{field: [a, b]}` ≙ SQL `IN (a, b)`).
- Top-level fields are AND-joined ({a: 1, b: 2} requires both to match).
- A field with a list of candidate keys (e.g. `date` → [`created_date`,
  `modified_date`]) is OR-joined across the candidates.
- A missing metadata field counts as a mismatch (AND-on-missing).
- `$and`, `$or`, `$not` operators are supported at any nesting level.
"""

from datetime import datetime
from typing import Any

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


_FIELD_ALIASES: dict[str, list[str]] = {
    "date": ["created_date", "modified_date"],
}

_RANGE_OPS = frozenset({"$gte", "$lte", "$gt", "$lt"})


_MEMBERSHIP_OPS = frozenset({"$in", "$nin", "$ne", "$eq", "$exists"})


def _match_membership(value: Any, condition: dict[str, Any]) -> bool:
    """MongoDB-style equality / membership operators.

    Multi-key conditions are AND-joined (same convention as range ops:
    `{$gte: 5, $lte: 10}`), e.g. `{$ne: 3, $in: [1, 2, 3]}` means "in the
    set AND not equal to 3".
    """
    for op, target in condition.items():
        if op == "$in":
            if not isinstance(target, list):
                raise ValueError(f"$in expects a list, got {type(target).__name__}")
            if value not in target:
                return False
        elif op == "$nin":
            if not isinstance(target, list):
                raise ValueError(f"$nin expects a list, got {type(target).__name__}")
            if value in target:
                return False
        elif op == "$eq":
            if value != target:
                return False
        elif op == "$ne":
            if value == target:
                return False
        elif op == "$exists":
            # Presence is determined at the field-lookup layer (a missing
            # field never reaches this function). Truthy target means
            # "value must not be None".
            if ((value is not None) if target else (value is None)) is False:
                return False
        else:
            raise ValueError(f"Unknown membership operator: {op}")
    return True


def _value_matches(value: Any, condition: Any) -> bool:
    """Test a single value against a single condition (no field lookup).

    Dict conditions with $-prefixed operators AND-join per-operator.
    Range ops ($gte, $lte, $gt, $lt) and membership ops ($in, $nin, $eq,
    $ne, $exists) can be freely mixed in the same condition — e.g.
    ``{"$gte": 5, "$ne": 3}`` means "≥ 5 AND ≠ 3". Unknown $-prefixed
    operators raise ValueError rather than silently no-op'ing.
    """
    if isinstance(condition, dict):
        ops = {k for k in condition if k.startswith("$")}
        if ops:
            unknown = ops - _RANGE_OPS - _MEMBERSHIP_OPS
            if unknown:
                raise ValueError(f"Unsupported operators in condition: {sorted(unknown)}")
            range_cond = {k: v for k, v in condition.items() if k in _RANGE_OPS}
            membership_cond = {k: v for k, v in condition.items() if k in _MEMBERSHIP_OPS}
            if range_cond and not _match_range(value, range_cond):
                return False
            return not (membership_cond and not _match_membership(value, membership_cond))
    if isinstance(condition, list):
        return value in condition
    # Scalar conditions are exact-equality, matching the authoritative SQL
    # path (``(chunk_metadata->>'field') = $n``). Both engines must select the
    # same chunks for a given filter dict regardless of which path runs.
    return value == condition


def _any_candidate_matches(obj: dict[str, Any], field: str, condition: Any) -> bool:
    """True iff ANY of the field's candidate keys exists in obj AND matches.

    A missing field counts as a mismatch — filter semantics are AND-on-missing
    at the top level.

    Exception: `{"$exists": False}` explicitly matches the ABSENT case. We
    special-case it here because `_value_matches` never sees the condition
    when the short-circuit `candidate in obj` is False.
    """
    candidates = _FIELD_ALIASES.get(field, [field])
    if isinstance(condition, dict) and set(condition) == {"$exists"}:
        field_present = any(candidate in obj for candidate in candidates)
        return field_present if condition["$exists"] else not field_present
    return any(candidate in obj and _value_matches(obj[candidate], condition) for candidate in candidates)


def _eval_filter(obj: dict[str, Any], flt: Any) -> bool:
    """Evaluate a filter tree against an object."""
    if not isinstance(flt, dict):
        return False

    if "$and" in flt and not all(_eval_filter(obj, sub) for sub in flt["$and"]):
        return False
    if "$or" in flt and not any(_eval_filter(obj, sub) for sub in flt["$or"]):
        return False
    if "$not" in flt:
        sub = flt["$not"]
        # A non-dict `$not` would be silently True here (because
        # _eval_filter returns False on non-dicts, and `not False` is
        # True — which makes the $not a no-op instead of a negation).
        # Reject malformed negations loudly rather than quietly accept.
        if not isinstance(sub, dict):
            raise ValueError(f"$not expects a dict subfilter, got {type(sub).__name__}")
        if _eval_filter(obj, sub):
            return False

    for field, condition in flt.items():
        if field in ("$and", "$or", "$not"):
            continue
        if not _any_candidate_matches(obj, field, condition):
            return False
    return True


class MetadataFilterMixin:
    """Mixin for metadata filtering in vector search."""

    def matches_metadata_filters(self, metadata: dict[str, Any], filters: dict[str, Any] | None) -> bool:
        if not filters:
            return True
        if not metadata:
            return False
        return _eval_filter(metadata, filters)

    def filter_documents_by_metadata(self, documents: list[Any], filters: dict[str, Any] | None) -> list[Any]:
        if not filters:
            return documents
        return [doc for doc in documents if self.matches_metadata_filters(getattr(doc, "metadata", {}), filters)]


def _match_range(value: Any, filter_value: dict[str, Any]) -> bool:
    """Match numeric or date ranges with $gte, $lte, $gt, $lt operators.

    Rejects unknown operators (e.g. `$foo`) up front — silently ignoring
    them would let malformed filters through undetected.
    """
    unknown_ops = set(filter_value) - _RANGE_OPS
    if unknown_ops:
        raise ValueError(f"Unknown range operators: {sorted(unknown_ops)}")
    if isinstance(value, (int, float)):
        if "$gte" in filter_value and value < filter_value["$gte"]:
            return False
        if "$lte" in filter_value and value > filter_value["$lte"]:
            return False
        if "$gt" in filter_value and value <= filter_value["$gt"]:
            return False
        return not ("$lt" in filter_value and value >= filter_value["$lt"])

    if isinstance(value, str):
        try:
            date_value = datetime.fromisoformat(value)
            for op, filter_date in filter_value.items():
                if isinstance(filter_date, str):
                    filter_date = datetime.fromisoformat(filter_date)

                if op == "$gte" and date_value < filter_date:
                    return False
                if op == "$lte" and date_value > filter_date:
                    return False
                if op == "$gt" and date_value <= filter_date:
                    return False
                if op == "$lt" and date_value >= filter_date:
                    return False
            return True
        except (ValueError, TypeError):
            pass

    return False
