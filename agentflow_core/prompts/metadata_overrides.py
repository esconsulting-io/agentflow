"""Shared helpers for DB-backed prompt block metadata overrides.

An override is the tenant's ``PromptBlockDefinition`` row for a code-registered block; its fields replace the
registration's metadata for the agents it applies to.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from agentflow_core.prompts.agent_targets import prompt_block_targets_runtime_agent

if TYPE_CHECKING:
    from agentflow_core.database.base import PromptBlockDefinition

# Sort position for blocks without an explicit ``order``: after every explicit
# order (framework blocks use 10–99, artifacts 500), ties broken by name.
UNORDERED_PROMPT_BLOCK_ORDER = 10_000


def effective_prompt_block_override(
    agent_name: str | None,
    override: PromptBlockDefinition | None,
) -> PromptBlockDefinition | None:
    """Return the override only when it applies to ``agent_name``.

    A DB override can retarget a code-managed dynamic block to a different agent.
    For all other agents the override must behave as absent, not as an unavailable or
    non-matching registration.
    """
    if override is None or agent_name is None:
        return override
    if override.agents and agent_name not in override.agents:
        return None
    return override


def prompt_block_available(override: PromptBlockDefinition | None) -> bool:
    """Return whether a code-registered block stays on: only an applicable DB row can turn it off."""
    return override is None or override.available


def prompt_block_targets_agent(
    reg: Any,
    agent_name: str | None,
    override: PromptBlockDefinition | None,
    *,
    role: Any = None,
) -> bool:
    """Return whether a registration applies to ``agent_name`` after overrides."""
    if agent_name is None:
        return True
    if override is not None:
        if override.agents:
            return agent_name in override.agents
        if getattr(reg, "roles", []):
            return prompt_block_targets_runtime_agent(reg, agent_name=agent_name, role=role)
        return True
    return prompt_block_targets_runtime_agent(reg, agent_name=agent_name, role=role)


def prompt_block_registrations_with_overrides(
    *,
    agent_name: str | None,
    role: Any = None,
    registrations: Iterable[Any],
    overrides: Mapping[str, PromptBlockDefinition],
) -> list[tuple[Any, PromptBlockDefinition | None]]:
    """Pair available, targeted registrations with their applicable metadata override."""
    resolved: list[tuple[Any, PromptBlockDefinition | None]] = []
    for reg in registrations:
        override = effective_prompt_block_override(agent_name, overrides.get(reg.name))
        if prompt_block_available(override) and prompt_block_targets_agent(
            reg,
            agent_name,
            override,
            role=role,
        ):
            resolved.append((reg, override))
    return resolved


def prompt_block_order(reg: Any, override: PromptBlockDefinition | None) -> int:
    """Return the effective prompt block sort order."""
    if override is not None and override.order is not None:
        return override.order
    order = getattr(reg, "order", None)
    return order if isinstance(order, int) and not isinstance(order, bool) else UNORDERED_PROMPT_BLOCK_ORDER


def prompt_block_ttl(reg: Any, override: PromptBlockDefinition | None) -> int | None:
    """Return the effective prompt block cache TTL."""
    if override is not None and override.ttl is not None:
        return override.ttl
    return getattr(reg, "ttl", None)
