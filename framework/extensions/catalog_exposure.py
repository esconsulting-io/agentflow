"""Read helpers for extension-supplied client catalog exposure policy."""

from __future__ import annotations

from collections.abc import Iterable

from framework.extensions.contributions import extension_contribution_registry


def is_tool_exposed_in_catalog(tool_name: str) -> bool:
    """Return whether a tool may appear in client configuration surfaces."""
    return tool_name not in extension_contribution_registry.hidden_catalog_tool_names()


def is_artifact_exposed_in_catalog(artifact_name: str) -> bool:
    """Return whether an artifact type may appear in client configuration surfaces."""
    return artifact_name not in extension_contribution_registry.hidden_catalog_artifact_names()


def exposed_tool_names(tool_names: Iterable[str]) -> frozenset[str]:
    """Filter tool names without consulting persistence or changing runtime availability."""
    hidden = extension_contribution_registry.hidden_catalog_tool_names()
    return frozenset(name for name in tool_names if name not in hidden)


def exposed_tool_name_count(tool_names: Iterable[str]) -> int:
    """Count catalog-visible tool names, keeping duplicates the caller passed in."""
    hidden = extension_contribution_registry.hidden_catalog_tool_names()
    return sum(1 for name in tool_names if name not in hidden)


def exposed_artifact_names(artifact_names: Iterable[str]) -> frozenset[str]:
    """Filter artifact names without consulting persistence or changing runtime availability."""
    hidden = extension_contribution_registry.hidden_catalog_artifact_names()
    return frozenset(name for name in artifact_names if name not in hidden)


def hidden_catalog_tool_names(tool_names: Iterable[str]) -> tuple[str, ...]:
    """Return the deterministic policy-hidden subset of exact tool names."""
    hidden = extension_contribution_registry.hidden_catalog_tool_names()
    return tuple(sorted(set(tool_names) & hidden))


__all__ = [
    "exposed_artifact_names",
    "exposed_tool_name_count",
    "exposed_tool_names",
    "hidden_catalog_tool_names",
    "is_artifact_exposed_in_catalog",
    "is_tool_exposed_in_catalog",
]
