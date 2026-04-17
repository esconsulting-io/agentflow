"""
Agent prompt block lookup — registry-driven.

Each block declares its own ``agent=[...]`` targeting at registration time
(via ``static_block``, ``@prompt_block``, or ``artifact(prompt=...)``).
``get_agent_blocks(name)`` computes that agent's base prompt block list from
the registry rather than from a centralized literal. Block order follows each
block's explicit ``order=`` value (or registration order when unspecified).
"""

from __future__ import annotations

from framework.prompts.block_registry import global_prompt_block_registry

# Tiebreaker for blocks without an explicit ``order``. Large enough that
# explicit orders (framework blocks at 10–99, artifacts at 500) all sort
# first; Python's stable sort preserves registration order within the tie.
_UNORDERED_SORT_KEY: int = 10_000


def get_agent_blocks(agent_name: str) -> list[str]:
    """Return the ordered list of agent-tier block names for ``agent_name``.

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
    regs = global_prompt_block_registry.get_blocks_for_agent(
        agent_name,
        tier="agent",
        renderable_only=True,
    )
    regs.sort(key=lambda r: (r.order if r.order is not None else _UNORDERED_SORT_KEY, r.name))
    return [r.name for r in regs]


def list_agents() -> list[str]:
    """List every agent name explicitly targeted by at least one block."""
    names: set[str] = set()
    for reg in global_prompt_block_registry.get_all_blocks():
        names.update(reg.agents)
    return sorted(names)


__all__ = ["get_agent_blocks", "list_agents"]
