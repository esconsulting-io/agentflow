"""Read helpers for extension-supplied client catalog exposure policy."""

from __future__ import annotations

from collections.abc import Iterable

from agentflow_core.plugins.contributed_resources import contributed_resources

# Implementations remain callable for already-saved direct executions, not new model calls or assignments.
REPLAY_ONLY_TOOL_NAMES = frozenset({"message_parent", "message_sub_agent", "get_sub_agent_progress", "stop_sub_agent"})


def is_tool_exposed_in_catalog(tool_name: str) -> bool:
    """Return whether a tool may appear in client configuration surfaces."""
    return (
        tool_name not in REPLAY_ONLY_TOOL_NAMES and tool_name not in contributed_resources.hidden_catalog_tool_names()
    )


def is_artifact_exposed_in_catalog(artifact_name: str) -> bool:
    """Return whether an artifact type may appear in client configuration surfaces."""
    return artifact_name not in contributed_resources.hidden_catalog_artifact_names()


def exposed_tool_names(tool_names: Iterable[str]) -> frozenset[str]:
    """Filter tool names without consulting persistence or changing runtime availability."""
    hidden = REPLAY_ONLY_TOOL_NAMES | contributed_resources.hidden_catalog_tool_names()
    return frozenset(name for name in tool_names if name not in hidden)


def exposed_tool_name_count(tool_names: Iterable[str]) -> int:
    """Count catalog-visible tool names, keeping duplicates the caller passed in."""
    hidden = REPLAY_ONLY_TOOL_NAMES | contributed_resources.hidden_catalog_tool_names()
    return sum(1 for name in tool_names if name not in hidden)


__all__ = [
    "exposed_tool_name_count",
    "exposed_tool_names",
    "is_artifact_exposed_in_catalog",
    "is_tool_exposed_in_catalog",
]
