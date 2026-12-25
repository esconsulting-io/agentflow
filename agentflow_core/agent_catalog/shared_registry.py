"""Process-local holder for the initialized agent registry."""

from __future__ import annotations

from typing import Any

from agentflow_core.utils.startup_slot import StartupSlot

agent_registry_slot: StartupSlot[Any] = StartupSlot(
    missing="Agent registry not initialized. set_agent_registry() must be called during application startup."
)


def set_agent_registry(registry: Any | None) -> None:
    """Set the shared agent registry reference during application startup."""
    agent_registry_slot.set(registry)


def get_agent_registry() -> Any:
    """Return the initialized shared agent registry."""
    return agent_registry_slot.get()
