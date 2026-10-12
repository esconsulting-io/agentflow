"""Metadata filtering for vector search results."""

from typing import Any

from framework.knowledge.metadata_filters import matches_metadata_filters, validate_metadata_filters


class MetadataFilterMixin:
    """Apply the same validated filter contract as the PostgreSQL search path."""

    def matches_metadata_filters(self, metadata: dict[str, Any], filters: dict[str, Any] | None) -> bool:
        if filters is None:
            return True
        validate_metadata_filters(filters)
        return matches_metadata_filters(metadata, filters)

    def filter_documents_by_metadata(self, documents: list[Any], filters: dict[str, Any] | None) -> list[Any]:
        if filters is None:
            return documents
        validate_metadata_filters(filters)
        return [doc for doc in documents if matches_metadata_filters(doc.metadata, filters)]
