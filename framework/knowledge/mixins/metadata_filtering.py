"""
Metadata filtering for vector search results.
"""

import logging
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)


class MetadataFilterMixin:
    """Mixin for metadata filtering in vector search."""

    def matches_metadata_filters(self, metadata: dict[str, Any], filters: dict[str, Any] | None) -> bool:
        if not filters:
            return True  # No filters = match everything
        if not metadata:
            return False  # Has filters but no metadata = no match

        def eval_filter(obj: dict[str, Any], flt: Any) -> bool:
            if isinstance(flt, dict) and any(k in flt for k in ("$and", "$or", "$not")):
                if "$and" in flt:
                    return all(eval_filter(obj, sub) for sub in flt["$and"])
                if "$or" in flt:
                    return any(eval_filter(obj, sub) for sub in flt["$or"])
                if "$not" in flt:
                    return not eval_filter(obj, flt["$not"])

            if isinstance(flt, dict):
                for field, condition in flt.items():
                    if field in ("$and", "$or", "$not"):
                        continue

                    field_candidates = ["created_date", "modified_date"] if field == "date" else [field]

                    for candidate in field_candidates:
                        if candidate not in obj:
                            continue

                        val = obj[candidate]

                        if isinstance(condition, dict) and any(op.startswith("$") for op in condition):
                            if _match_range(val, condition):
                                return True
                        elif isinstance(condition, list):
                            if val in condition:
                                return True
                        elif isinstance(condition, str) and isinstance(val, str):
                            if condition.lower() in val.lower() or val == condition:
                                return True
                        elif val == condition:
                            return True
                    else:
                        return False
                return True
            return False

        return eval_filter(metadata, filters)

    def filter_documents_by_metadata(self, documents: list[Any], filters: dict[str, Any] | None) -> list[Any]:
        if not filters:
            return documents
        return [doc for doc in documents if self.matches_metadata_filters(getattr(doc, "metadata", {}), filters)]


def _match_range(value: Any, filter_value: dict[str, Any]) -> bool:
    """Match numeric or date ranges with $gte, $lte, $gt, $lt operators."""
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
            date_value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            for op, filter_date in filter_value.items():
                if isinstance(filter_date, str):
                    filter_date = datetime.fromisoformat(filter_date.replace("Z", "+00:00"))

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
