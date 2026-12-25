"""
Agent prompt block lookup — registry-driven.

Each prompt block declares its agent or role targeting at registration time.
``get_agent_blocks(name)`` computes that agent's base prompt block list from
the registry rather than from a centralized literal. Block order follows each
block's explicit ``order=`` value, with ties broken by block name.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from agentflow_core.prompts.agent_targets import validate_agent_execution_role
from agentflow_core.prompts.block_registry import prompt_block_registry
from agentflow_core.prompts.metadata_overrides import (
    UNORDERED_PROMPT_BLOCK_ORDER,
    effective_prompt_block_override,
    prompt_block_available,
    prompt_block_order,
    prompt_block_registrations_with_overrides,
    prompt_block_targets_agent,
)

if TYPE_CHECKING:
    from agentflow_core.database.base import PromptBlockDefinition


def get_agent_blocks(agent_name: str | None, *, role: Any = None) -> list[str]:
    """Return the ordered list of static block names for ``agent_name``.

    Blocks are included when their targeting matches the agent (omitted
    targeting means all agents, or the name must be in the target set).
    An unnamed builder includes global blocks and any explicitly matching role.
    Blocks registered with ``default_enabled=False`` are excluded.

    Blocks are sorted by ``(order, name)``. The ``name`` tiebreaker makes the
    render sequence deterministic purely from registry state — it does not
    depend on registration order, discovery-walk order, or filesystem
    iteration order. Relevant because every auto-registered artifact teaching
    block shares the same ``order`` value (so only the tiebreaker distinguishes
    them), and LLM prompt caches depend on byte-identical ordering.
    """
    role = validate_agent_execution_role(role)
    regs = [
        reg
        for reg in prompt_block_registry.list(agent_name, role=role, block_type="static")
        # ``default_enabled: false`` blocks stay registered and enableable via
        # an explicit prompt config but never join a default composition.
        if reg.default_enabled and (agent_name is not None or (not reg.agents and (not reg.roles or role in reg.roles)))
    ]
    regs.sort(key=lambda r: (r.order if r.order is not None else UNORDERED_PROMPT_BLOCK_ORDER, r.name))
    return [r.name for r in regs]


def get_agent_blocks_with_overrides(
    agent_name: str,
    *,
    role: Any = None,
    prompt_block_overrides: Mapping[str, PromptBlockDefinition] | None = None,
) -> list[str]:
    """Return effective static block defaults after tenant metadata overrides."""
    if not prompt_block_overrides:
        return get_agent_blocks(agent_name, role=role)

    registrations = [
        (reg, override)
        for reg, override in prompt_block_registrations_with_overrides(
            agent_name=agent_name,
            role=role,
            registrations=prompt_block_registry.list(None, block_type="static"),
            overrides=prompt_block_overrides,
        )
        if reg.default_enabled
    ]
    registrations.sort(key=lambda item: (prompt_block_order(item[0], item[1]), item[0].name))
    return [reg.name for reg, _override in registrations]


def get_agent_static_content_overrides(
    agent_name: str,
    *,
    role: Any = None,
    prompt_block_overrides: Mapping[str, PromptBlockDefinition] | None = None,
) -> dict[str, str]:
    """Return effective static content overrides that apply to ``agent_name``."""
    content_overrides: dict[str, str] = {}
    if not prompt_block_overrides:
        return content_overrides

    for block_id, override in prompt_block_overrides.items():
        if override.type != "static" or override.body is None:
            continue
        reg = prompt_block_registry.get_block(block_id)
        if reg is None:
            content_overrides[block_id] = override.body
            continue
        if reg.block_type != "static":
            continue
        effective_override = effective_prompt_block_override(agent_name, override)
        if (
            effective_override is None
            or not prompt_block_available(effective_override)
            or not prompt_block_targets_agent(reg, agent_name, effective_override, role=role)
        ):
            continue
        content_overrides[block_id] = override.body
    return content_overrides


__all__ = [
    "get_agent_blocks",
    "get_agent_blocks_with_overrides",
    "get_agent_static_content_overrides",
]
