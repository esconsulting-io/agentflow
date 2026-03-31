"""
Metadata handling utilities for search result enrichment.

Document.metadata is always a plain dict[str, Any]. These helpers do
simple dict merges — nothing more.
"""

from typing import Any


def merge_metadata(metadata: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
    """
    Return a new dict with updates merged into metadata.

    Args:
        metadata: Original metadata dict
        updates: Fields to add/overwrite

    Returns:
        New dict with merged fields
    """
    return {**metadata, **updates}
