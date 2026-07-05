"""Shared helpers for DB-backed prompt block metadata overrides."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from framework.prompts.agent_targets import prompt_block_targets_runtime_agent, validate_prompt_block_agents
from framework.prompts.errors import PromptBlockContractError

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


def validate_prompt_block_overrides(
    overrides: Mapping[str, Mapping[str, Any]] | None,
    *,
    field_name: str = "prompt_block_overrides",
) -> Mapping[str, Mapping[str, Any]]:
    """Validate the outer prompt-block override map shape."""
    if overrides is None:
        return {}
    if not isinstance(overrides, Mapping):
        raise PromptBlockContractError(f"{field_name} must be an object")
    for block_name, override in overrides.items():
        if not isinstance(block_name, str) or not block_name:
            raise PromptBlockContractError(f"{field_name} keys must be non-empty strings")
        if block_name != block_name.strip():
            raise PromptBlockContractError(f"{field_name} keys cannot contain leading or trailing whitespace")
        if not isinstance(override, Mapping):
            raise PromptBlockContractError(f"{field_name}[{block_name!r}] must be an object")
    return overrides


def _validate_override_agent_targets(override: Mapping[str, Any] | None) -> list[str] | None:
    if override is None:
        return None
    if not isinstance(override, Mapping):
        raise PromptBlockContractError("prompt block override must be an object")
    if "agents" not in override:
        return None
    return validate_prompt_block_agents(override["agents"], allow_empty=True)


def effective_prompt_block_override(
    agent_name: str | None,
    override: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    """Return the override only when it applies to ``agent_name``.

    A DB override can retarget a code-managed dynamic block to a different agent.
    For all other agents the override must behave as absent, not as a disabled or
    non-matching registration.
    """
    if override is None:
        return None
    agents = _validate_override_agent_targets(override)
    if agent_name is None:
        return override
    if agents and agent_name not in agents:
        return None
    return override


def prompt_block_enabled(reg: Any, override: Mapping[str, Any] | None) -> bool:
    """Return whether a registration remains enabled after an applicable override."""
    if override is not None and not isinstance(override, Mapping):
        raise PromptBlockContractError("prompt block override must be an object")
    if isinstance(override, Mapping) and "enabled" in override:
        if not isinstance(override["enabled"], bool):
            raise PromptBlockContractError("prompt block override enabled must be a boolean")
        return override["enabled"]
    return bool(reg.enabled)


def prompt_block_targets_agent(
    reg: Any,
    agent_name: str | None,
    override: Mapping[str, Any] | None,
    *,
    role: Any = None,
) -> bool:
    """Return whether a registration applies to ``agent_name`` after overrides."""
    override_agents = _validate_override_agent_targets(override)
    if agent_name is None:
        return True
    if override_agents is not None:
        if override_agents:
            return agent_name in override_agents
        if getattr(reg, "roles", []):
            return prompt_block_targets_runtime_agent(reg, agent_name=agent_name, role=role)
        return True
    return prompt_block_targets_runtime_agent(reg, agent_name=agent_name, role=role)


def prompt_block_registrations_with_overrides(
    *,
    agent_name: str | None,
    role: Any = None,
    registrations: Iterable[Any],
    overrides: Mapping[str, Mapping[str, Any]],
) -> list[tuple[Any, Mapping[str, Any] | None]]:
    """Pair enabled, targeted registrations with their applicable metadata override."""
    resolved: list[tuple[Any, Mapping[str, Any] | None]] = []
    for reg in registrations:
        override = effective_prompt_block_override(agent_name, overrides.get(reg.name))
        if prompt_block_enabled(reg, override) and prompt_block_targets_agent(
            reg,
            agent_name,
            override,
            role=role,
        ):
            resolved.append((reg, override))
    return resolved


def prompt_block_order(reg: Any, override: Mapping[str, Any] | None, *, default: int = 10_000) -> int:
    """Return the effective prompt block sort order."""
    if override is not None and not isinstance(override, Mapping):
        raise PromptBlockContractError("prompt block override must be an object")
    if isinstance(override, Mapping) and "order" in override and override["order"] is not None:
        if isinstance(override["order"], bool) or not isinstance(override["order"], int):
            raise PromptBlockContractError("prompt block override order must be an integer")
        return override["order"]
    order = getattr(reg, "order", None)
    return order if isinstance(order, int) and not isinstance(order, bool) else default


def prompt_block_ttl(reg: Any, override: Mapping[str, Any] | None) -> int | None:
    """Return the effective prompt block cache TTL."""
    if override is not None and not isinstance(override, Mapping):
        raise PromptBlockContractError("prompt block override must be an object")
    if isinstance(override, Mapping) and "ttl" in override and override["ttl"] is not None:
        if isinstance(override["ttl"], bool) or not isinstance(override["ttl"], int):
            raise PromptBlockContractError("prompt block override ttl must be an integer")
        return override["ttl"]
    return getattr(reg, "ttl", None)


def prompt_block_agents(reg: Any, override: Mapping[str, Any] | None) -> list[str]:
    """Return the effective agent target list for prompt block metadata."""
    override_agents = _validate_override_agent_targets(override)
    if override_agents is not None:
        return override_agents
    agents = getattr(reg, "agents", [])
    return list(agents) if isinstance(agents, list) else []
