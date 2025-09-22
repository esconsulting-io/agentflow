"""
Efficient metadata handling utilities to reduce memory copy operations.

This module provides optimized functions for metadata manipulation that avoid
unnecessary copying and implement copy-on-write semantics.
"""

from dataclasses import dataclass
from typing import Any
from weakref import WeakValueDictionary


@dataclass
class MetadataUpdate:
    """Represents a pending metadata update."""

    key: str
    value: Any
    is_custom: bool = False


class LazyMetadataProxy:
    """
    Lazy metadata proxy that defers copying until actual modification.

    This implements copy-on-write semantics for metadata to avoid unnecessary
    memory allocations during read-only operations.
    """

    def __init__(self, original_metadata):
        self._original = original_metadata
        self._updates: dict[str, Any] = {}
        self._custom_updates: dict[str, Any] = {}
        self._copied = False
        self._materialized = None

    def update(self, key: str, value: Any, is_custom: bool = False):
        """Update a metadata field lazily."""
        if is_custom:
            self._custom_updates[key] = value
        else:
            self._updates[key] = value

    def update_multiple(
        self, updates: dict[str, Any], custom_updates: dict[str, Any] | None = None
    ):
        """Update multiple metadata fields efficiently."""
        self._updates.update(updates)
        if custom_updates:
            self._custom_updates.update(custom_updates)

    @property
    def materialized(self):
        """Get the materialized (copied and updated) metadata."""
        if not self._copied:
            # Create copy only when needed
            if hasattr(self._original, "model_copy"):
                self._materialized = self._original.model_copy()
            elif hasattr(self._original, "copy"):
                self._materialized = self._original.copy()
            else:
                self._materialized = dict(self._original) if self._original else {}

            # Apply updates
            for key, value in self._updates.items():
                if hasattr(self._materialized, key):
                    setattr(self._materialized, key, value)
                elif hasattr(self._materialized, "custom"):
                    if (
                        not hasattr(self._materialized, "custom")
                        or self._materialized.custom is None
                    ):
                        self._materialized.custom = {}
                    self._materialized.custom[key] = value
                else:
                    self._materialized[key] = value

            # Apply custom updates
            if self._custom_updates and hasattr(self._materialized, "custom"):
                if self._materialized.custom is None:
                    self._materialized.custom = {}
                self._materialized.custom.update(self._custom_updates)

            self._copied = True

        return self._materialized


def enrich_metadata_efficiently(
    original_metadata,
    updates: dict[str, Any],
    custom_updates: dict[str, Any] | None = None,
) -> LazyMetadataProxy:
    """
    Efficiently enrich metadata with updates using lazy copying.

    Args:
        original_metadata: Original metadata object
        updates: Regular metadata updates
        custom_updates: Custom field updates

    Returns:
        LazyMetadataProxy that materializes only when needed
    """
    proxy = LazyMetadataProxy(original_metadata)
    proxy.update_multiple(updates, custom_updates)
    return proxy


def batch_enrich_metadata(metadata_objects: list, updates_list: list) -> list:
    """
    Batch enrich multiple metadata objects efficiently.

    Args:
        metadata_objects: List of metadata objects
        updates_list: List of update dictionaries (same length as metadata_objects)

    Returns:
        List of LazyMetadataProxy objects
    """
    if len(metadata_objects) != len(updates_list):
        raise ValueError("metadata_objects and updates_list must have same length")

    return [
        enrich_metadata_efficiently(meta, updates)
        for meta, updates in zip(metadata_objects, updates_list, strict=False)
    ]


# Global cache for frequently accessed metadata patterns
_metadata_cache = WeakValueDictionary()


def get_cached_metadata_pattern(
    updates: dict[str, Any], custom_updates: dict[str, Any] | None = None
) -> str:
    """
    Get a cache key for metadata update patterns.

    Args:
        updates: Regular metadata updates
        custom_updates: Custom field updates

    Returns:
        Cache key string
    """
    import hashlib
    import json

    # Create deterministic key from updates
    key_data = {"updates": updates, "custom": custom_updates or {}}
    key_str = json.dumps(key_data, sort_keys=True, default=str)
    return hashlib.md5(key_str.encode()).hexdigest()


def create_immutable_metadata(base_metadata, **updates) -> dict[str, Any]:
    """
    Create immutable metadata by freezing the structure.

    This prevents accidental modifications and reduces memory usage for
    read-only metadata access patterns.

    Args:
        base_metadata: Base metadata to extend
        **updates: Additional fields to add

    Returns:
        Immutable metadata dictionary
    """
    if hasattr(base_metadata, "model_dump"):
        result = base_metadata.model_dump()
    elif hasattr(base_metadata, "dict"):
        result = base_metadata.dict()
    elif isinstance(base_metadata, dict):
        result = base_metadata.copy()
    else:
        result = {}

    result.update(updates)

    # Create immutable view
    return frozendict(result) if "frozendict" in globals() else result


# Simple frozendict implementation for environments without it
class frozendict(dict):
    """Immutable dictionary implementation."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._hash = None

    def __setitem__(self, key, value):
        raise TypeError("'frozendict' object does not support item assignment")

    def __delitem__(self, key):
        raise TypeError("'frozendict' object does not support item deletion")

    def update(self, *args, **kwargs):
        raise TypeError("'frozendict' object does not support update")

    def clear(self):
        raise TypeError("'frozendict' object does not support clear")

    def __hash__(self):
        if self._hash is None:
            self._hash = hash(tuple(sorted(self.items())))
        return self._hash
