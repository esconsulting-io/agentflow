"""Shared helpers for DB-backed prompt block metadata overrides."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

PROMPT_BLOCK_METADATA_OVERRIDE_FIELDS = (
    "description",
    "message",
    "mode",
    "scope",
    "tags",
    "order",
    "ttl",
    "agents",
    "enabled",
    "content",
)


def _validate_agent_targets(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    agents: list[str] = []
    for index, agent in enumerate(value):
        if not isinstance(agent, str) or not agent:
            raise ValueError(f"prompt block override agent target at index {index} must be a non-empty string")
        if agent != agent.strip():
            raise ValueError(
                f"prompt block override agent target at index {index} cannot include leading or trailing whitespace"
            )
        agents.append(agent)
    return agents


def effective_prompt_block_override(
    agent_name: str | None,
    override: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    """Return the override only when it applies to ``agent_name``.

    A DB override can retarget a code-managed dynamic block to a different agent.
    For all other agents the override must behave as absent, not as a disabled or
    non-matching registration.
    """
    if not isinstance(override, Mapping):
        return None
    agents = _validate_agent_targets(override.get("agents"))
    if agent_name is None:
        return override
    if agents and agent_name not in agents:
        return None
    return override


def prompt_block_enabled(reg: Any, override: Mapping[str, Any] | None) -> bool:
    """Return whether a registration remains enabled after an applicable override."""
    if isinstance(override, Mapping) and override.get("enabled") is False:
        return False
    return bool(reg.enabled)


def prompt_block_targets_agent(reg: Any, agent_name: str | None, override: Mapping[str, Any] | None) -> bool:
    """Return whether a registration applies to ``agent_name`` after overrides."""
    override_agents = _validate_agent_targets(override.get("agents")) if isinstance(override, Mapping) else None
    if agent_name is None:
        return True
    if override_agents is not None:
        return not override_agents or agent_name in override_agents
    return not reg.agents or agent_name in reg.agents


def prompt_block_registrations_with_overrides(
    *,
    agent_name: str | None,
    registrations: Iterable[Any],
    overrides: Mapping[str, Mapping[str, Any]],
) -> list[tuple[Any, Mapping[str, Any] | None]]:
    """Pair enabled, targeted registrations with their applicable metadata override."""
    resolved: list[tuple[Any, Mapping[str, Any] | None]] = []
    for reg in registrations:
        override = effective_prompt_block_override(agent_name, overrides.get(reg.name))
        if prompt_block_enabled(reg, override) and prompt_block_targets_agent(reg, agent_name, override):
            resolved.append((reg, override))
    return resolved


def prompt_block_order(reg: Any, override: Mapping[str, Any] | None, *, default: int = 10_000) -> int:
    """Return the effective prompt block sort order."""
    if (
        isinstance(override, Mapping)
        and isinstance(override.get("order"), int)
        and not isinstance(override["order"], bool)
    ):
        return override["order"]
    order = getattr(reg, "order", None)
    return order if isinstance(order, int) and not isinstance(order, bool) else default


def prompt_block_ttl(reg: Any, override: Mapping[str, Any] | None) -> int | None:
    """Return the effective prompt block cache TTL."""
    if isinstance(override, Mapping) and isinstance(override.get("ttl"), int) and not isinstance(override["ttl"], bool):
        return override["ttl"]
    return getattr(reg, "ttl", None)


def prompt_block_agents(reg: Any, override: Mapping[str, Any] | None) -> list[str]:
    """Return the effective agent target list for prompt block metadata."""
    override_agents = _validate_agent_targets(override.get("agents")) if isinstance(override, Mapping) else None
    if override_agents is not None:
        return override_agents
    agents = getattr(reg, "agents", [])
    return list(agents) if isinstance(agents, list) else []
