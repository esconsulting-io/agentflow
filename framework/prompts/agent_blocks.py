"""
Agent prompt block lookup — registry-driven.

Each block declares its own ``agents=[...]`` targeting at registration time
(via ``static_block``, ``@prompt_block``, or ``artifact(prompt=...)``).
``get_agent_blocks(name)`` computes that agent's base prompt block list from
the registry rather than from a centralized literal. Block order follows each
block's explicit ``order=`` value (or registration order when unspecified).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from framework.prompts.block_registry import PromptBlockRegistration, prompt_block_registry
from framework.prompts.configuration import CUSTOM_INSTRUCTIONS_BLOCK_ID
from framework.prompts.metadata_overrides import (
    effective_prompt_block_override,
    prompt_block_enabled,
    prompt_block_order,
    prompt_block_targets_agent,
)

# Tiebreaker for blocks without an explicit ``order``. Large enough that
# explicit orders (framework blocks at 10–99, artifacts at 500) all sort
# first; Python's stable sort preserves registration order within the tie.
_UNORDERED_SORT_KEY: int = 10_000


def get_agent_blocks(agent_name: str) -> list[str]:
    """Return the ordered list of static block names for ``agent_name``.

    Blocks are included when their targeting matches the agent (empty ``agents``
    list means all agents, or the name must be in the list). Sync-renderer-only
    blocks (``datetime``, ``custom``, ``examples``) are excluded — they are
    called on demand by PromptBuilder rather than auto-injected.

    Blocks are sorted by ``(order, name)``. The ``name`` tiebreaker makes the
    render sequence deterministic purely from registry state — it does not
    depend on registration order, discovery-walk order, or filesystem
    iteration order. Relevant because every auto-registered artifact teaching
    block shares the same ``order`` value (so only the tiebreaker distinguishes
    them), and LLM prompt caches depend on byte-identical ordering.
    """
    regs = prompt_block_registry.list(
        agent_name,
        block_type="static",
        renderable_only=True,
    )
    regs.sort(key=lambda r: (r.order if r.order is not None else _UNORDERED_SORT_KEY, r.name))
    return [r.name for r in regs]


def get_agent_blocks_with_overrides(
    agent_name: str,
    prompt_block_overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[str]:
    """Return effective static block defaults after tenant metadata overrides."""
    if not prompt_block_overrides:
        return get_agent_blocks(agent_name)

    registrations: list[tuple[PromptBlockRegistration, Mapping[str, Any] | None]] = []
    for reg in prompt_block_registry.list(None, block_type="static", renderable_only=True):
        override = effective_prompt_block_override(agent_name, prompt_block_overrides.get(reg.name))
        if not prompt_block_enabled(reg, override) or not prompt_block_targets_agent(reg, agent_name, override):
            continue
        registrations.append((reg, override))

    registrations.sort(key=lambda item: (prompt_block_order(item[0], item[1]), item[0].name))
    return [reg.name for reg, _override in registrations]


def filter_agent_static_block_ids(
    agent_name: str,
    static_block_ids: list[str],
    prompt_block_overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[str]:
    """Keep only static block IDs currently available to ``agent_name``."""
    if not prompt_block_overrides:
        return static_block_ids

    allowed_block_ids = set(get_agent_blocks_with_overrides(agent_name, prompt_block_overrides))
    allowed_block_ids.add(CUSTOM_INSTRUCTIONS_BLOCK_ID)
    return [block_id for block_id in static_block_ids if block_id in allowed_block_ids]


def get_agent_static_content_overrides(
    agent_name: str,
    prompt_block_overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, str]:
    """Return effective static content overrides that apply to ``agent_name``."""
    content_overrides: dict[str, str] = {}
    if not prompt_block_overrides:
        return content_overrides

    for block_id, override in prompt_block_overrides.items():
        if not isinstance(override, Mapping) or override.get("type") != "static":
            continue
        reg = prompt_block_registry.get_block(block_id)
        if reg is None or reg.block_type != "static":
            continue
        effective_override = effective_prompt_block_override(agent_name, override)
        if (
            not isinstance(effective_override, Mapping)
            or not prompt_block_enabled(reg, effective_override)
            or not prompt_block_targets_agent(reg, agent_name, effective_override)
        ):
            continue
        content = effective_override.get("content")
        if isinstance(content, str):
            content_overrides[block_id] = content
    return content_overrides


def list_agents() -> list[str]:
    """List every agent name explicitly targeted by at least one block."""
    names: set[str] = set()
    for reg in prompt_block_registry.get_all_blocks():
        names.update(reg.agents)
    return sorted(names)


__all__ = [
    "filter_agent_static_block_ids",
    "get_agent_blocks",
    "get_agent_blocks_with_overrides",
    "get_agent_static_content_overrides",
    "list_agents",
]
