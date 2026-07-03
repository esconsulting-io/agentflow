"""Shared validation for prompt block agent targets."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from framework.prompts.errors import PromptBlockContractError

UNSUPPORTED_PROMPT_BLOCK_AGENT_ALIASES = frozenset({"all_agents", "all_sub_agents", "root_agent"})


def validate_prompt_block_agents(
    agents: Any,
    *,
    known_agent_names: Collection[str] | None = None,
    allow_empty: bool = False,
) -> list[str]:
    """Validate exact ``agents`` values for prompt block targeting.

    Code-managed prompt registrations use ``None`` to mean all agents and
    reject ``[]`` as ambiguous. DB prompt-block rows persist all-agent
    targeting as ``[]``; those call sites must opt in with ``allow_empty``.
    """
    if agents is None:
        return []
    if agents == []:
        if allow_empty:
            return []
        raise PromptBlockContractError("prompt block ``agents=[]`` is ambiguous; omit agents to target all agents")
    if isinstance(agents, str):
        raise PromptBlockContractError(
            "prompt block ``agents`` must be list[str] | None; got str. "
            "Wrap single-agent values in a list, e.g. agents=['MainAgent']."
        )
    if not isinstance(agents, list):
        raise PromptBlockContractError("prompt block ``agents`` must be list[str] | None")

    known = frozenset(known_agent_names) if known_agent_names is not None else None
    validated: list[str] = []
    seen: set[str] = set()
    for index, agent_name in enumerate(agents):
        if not isinstance(agent_name, str):
            raise PromptBlockContractError(f"agent name at index {index} must be a string")
        if not agent_name:
            raise PromptBlockContractError(f"agent name at index {index} cannot be blank")
        if agent_name != agent_name.strip():
            raise PromptBlockContractError(f"agent name at index {index} cannot contain leading or trailing whitespace")
        if agent_name in UNSUPPORTED_PROMPT_BLOCK_AGENT_ALIASES:
            raise PromptBlockContractError(
                f"prompt block agent alias {agent_name!r} is not supported; "
                "list exact agent names or omit agents to target all agents"
            )
        if agent_name in seen:
            raise PromptBlockContractError(f"duplicate agent name {agent_name!r}")
        if known is not None and agent_name not in known:
            raise PromptBlockContractError(f"unknown agent name {agent_name!r}")
        seen.add(agent_name)
        validated.append(agent_name)
    return validated
