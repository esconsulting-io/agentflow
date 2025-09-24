"""
Shared metadata filtering utilities for vector database implementations.

This module provides consistent metadata filtering logic that can be used across
different vector database implementations.
"""

import logging
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)


class MetadataFilter(ABC):
    """Abstract base class for metadata filters."""

    @abstractmethod
    def matches(self, metadata: dict[str, Any], filter_value: Any) -> bool:
        """Check if metadata matches the filter criteria."""
        pass


class ExactMatchFilter(MetadataFilter):
    """Filter that requires exact value match."""

    def matches(self, metadata: dict[str, Any], filter_value: Any) -> bool:
        """Check for exact match."""
        return metadata == filter_value


class ContainsFilter(MetadataFilter):
    """Filter that checks if metadata contains the filter value."""

    def matches(self, metadata: dict[str, Any], filter_value: Any) -> bool:
        """Check if metadata contains filter value."""
        if isinstance(metadata, str) and isinstance(filter_value, str):
            return filter_value.lower() in metadata.lower()
        elif isinstance(metadata, list):
            return filter_value in metadata
        return False


class RangeFilter(MetadataFilter):
    """Filter for range-based queries (e.g., dates, numbers)."""

    def matches(self, metadata: dict[str, Any], filter_value: dict[str, Any]) -> bool:
        """
        Check if metadata value falls within range.

        Filter value should be dict with $gte, $lte, $gt, $lt operators.
        """
        if not isinstance(filter_value, dict):
            return False

        value = metadata

        # Handle numeric ranges
        if isinstance(value, (int, float)):
            if "$gte" in filter_value and value < filter_value["$gte"]:
                return False
            if "$lte" in filter_value and value > filter_value["$lte"]:
                return False
            if "$gt" in filter_value and value <= filter_value["$gt"]:
                return False
            if "$lt" in filter_value and value >= filter_value["$lt"]:
                return False
            return True

        # Handle date ranges
        elif isinstance(value, str):
            try:
                # Try to parse as ISO date
                date_value = datetime.fromisoformat(value.replace("Z", "+00:00"))

                for op, filter_date in filter_value.items():
                    if isinstance(filter_date, str):
                        filter_date = datetime.fromisoformat(
                            filter_date.replace("Z", "+00:00")
                        )

                    if (
                        op == "$gte"
                        and date_value < filter_date
                        or op == "$lte"
                        and date_value > filter_date
                        or op == "$gt"
                        and date_value <= filter_date
                        or op == "$lt"
                        and date_value >= filter_date
                    ):
                        return False

                return True
            except (ValueError, TypeError):
                # Not a valid date, fall back to string comparison
                return str(value) == str(filter_value)

        return False


class MetadataFilterMixin:
    """
    Mixin providing shared metadata filtering functionality.

    This mixin can be used by any vector database implementation to provide
    consistent metadata filtering behavior.
    """

    def __init__(self):
        self._filter_registry = {
            "exact": ExactMatchFilter(),
            "contains": ContainsFilter(),
            "range": RangeFilter(),
        }

    def matches_metadata_filters(
        self, metadata: dict[str, Any], filters: dict[str, Any] | None
    ) -> bool:
        """
        Check if document metadata matches all provided filters.

        Args:
            metadata: Document metadata to check
            filters: Filter criteria to apply

        Returns:
            True if metadata matches all filters, False otherwise

        Example:
            >>> mixin = MetadataFilterMixin()
            >>> metadata = {"author": "John", "date": "2023-01-01", "category": "research"}
            >>> filters = {"author": "John", "date": {"$gte": "2023-01-01"}}
            >>> mixin.matches_metadata_filters(metadata, filters)
            True
        """
        if not filters:
            return True

        if not metadata:
            return False

        def eval_filter(obj: dict[str, Any], flt: Any) -> bool:
            # Boolean logic support
            if isinstance(flt, dict) and any(k in flt for k in ("$and", "$or", "$not")):
                if "$and" in flt:
                    return all(eval_filter(obj, sub) for sub in flt["$and"])
                if "$or" in flt:
                    return any(eval_filter(obj, sub) for sub in flt["$or"])
                if "$not" in flt:
                    return not eval_filter(obj, flt["$not"])

            # Field-level conditions
            if isinstance(flt, dict):
                for field, condition in flt.items():
                    # Skip boolean keys already handled
                    if field in ("$and", "$or", "$not"):
                        continue

                    # Alias mapping for dates
                    field_candidates = [field]
                    if field == "date":
                        field_candidates = ["created_date", "modified_date"]

                    matched_any_field = False
                    for candidate in field_candidates:
                        if candidate not in obj:
                            continue
                        metadata_value = obj[candidate]

                        if isinstance(condition, dict) and any(
                            op.startswith("$") for op in condition.keys()
                        ):
                            # Range or operator filter
                            if self._filter_registry["range"].matches(
                                metadata_value, condition
                            ):
                                matched_any_field = True
                                break
                        elif isinstance(condition, list):
                            # $in-style if provided as list
                            if metadata_value in condition:
                                matched_any_field = True
                                break
                        elif isinstance(condition, str) and isinstance(
                            metadata_value, str
                        ):
                            if self._filter_registry["contains"].matches(
                                metadata_value, condition
                            ) or self._filter_registry["exact"].matches(
                                metadata_value, condition
                            ):
                                matched_any_field = True
                                break
                        else:
                            if self._filter_registry["exact"].matches(
                                metadata_value, condition
                            ):
                                matched_any_field = True
                                break

                    if not matched_any_field:
                        return False

                return True

            # Unsupported filter type at top-level
            return False

        try:
            return eval_filter(metadata, filters)
        except Exception as e:
            logger.warning(f"Error applying metadata filters: {e}")
            return False

    def convert_filters_to_chroma_format(
        self, filters: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """
        Convert generic filters to ChromaDB-specific format.

        Args:
            filters: Generic filter dict

        Returns:
            ChromaDB-compatible filter dict
        """
        if not filters:
            return None

        chroma_filters = {}

        for field, filter_value in filters.items():
            if isinstance(filter_value, dict) and any(
                op.startswith("$") for op in filter_value.keys()
            ):
                # Range filters - convert to ChromaDB format
                if "$gte" in filter_value:
                    chroma_filters[field] = {"$gte": filter_value["$gte"]}
                elif "$lte" in filter_value:
                    chroma_filters[field] = {"$lte": filter_value["$lte"]}
                elif "$gt" in filter_value:
                    chroma_filters[field] = {"$gt": filter_value["$gt"]}
                elif "$lt" in filter_value:
                    chroma_filters[field] = {"$lt": filter_value["$lt"]}
                else:
                    # Unsupported operator, use exact match
                    chroma_filters[field] = {"$eq": filter_value}
            elif isinstance(filter_value, list):
                # $in equivalent
                chroma_filters[field] = {"$in": filter_value}
            else:
                # Simple equality
                chroma_filters[field] = {"$eq": filter_value}

        return chroma_filters if chroma_filters else None

    def filter_documents_by_metadata(
        self, documents: list[Any], filters: dict[str, Any] | None
    ) -> list[Any]:
        """
        Filter a list of documents by metadata criteria.

        Args:
            documents: List of document objects with metadata attribute
            filters: Filter criteria

        Returns:
            Filtered list of documents
        """
        if not filters:
            return documents

        filtered_docs = []
        for doc in documents:
            doc_metadata = getattr(doc, "metadata", {})
            if self.matches_metadata_filters(doc_metadata, filters):
                filtered_docs.append(doc)

        return filtered_docs

    def add_filter_type(self, filter_name: str, filter_impl: MetadataFilter):
        """
        Add a custom filter type.

        Args:
            filter_name: Name for the filter type
            filter_impl: Filter implementation
        """
        self._filter_registry[filter_name] = filter_impl
