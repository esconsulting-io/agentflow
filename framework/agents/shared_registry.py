"""Process-local holder for the initialized agent registry."""

from __future__ import annotations

from typing import Any

_agent_registry: Any | None = None


def set_agent_registry(registry: Any | None) -> None:
    """Set the shared agent registry reference during application startup."""
    global _agent_registry
    _agent_registry = registry


def get_agent_registry() -> Any:
    """Return the initialized shared agent registry."""
    if _agent_registry is not None:
        return _agent_registry
    raise RuntimeError(
        "Agent registry not initialized. set_agent_registry() must be called during application startup."
    )
