"""Shared validation for prompt block agent targets."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from framework.execution_contract import ExecutionType
from framework.prompts.errors import PromptBlockContractError
from framework.utils.validation import validate_unique_string_list

UNSUPPORTED_PROMPT_BLOCK_AGENT_ALIASES = frozenset({"all_agents", "all_sub_agents", "root_agent"})
PROMPT_BLOCK_ROLE_VALUES = frozenset({ExecutionType.AGENT.value, ExecutionType.SUB_AGENT.value})


def validate_agent_execution_role(role: ExecutionType | str | None) -> str | None:
    """Validate an agent execution role and return its ``ExecutionType`` value."""
    if role is None:
        return None
    if isinstance(role, ExecutionType):
        value = role.value
    elif isinstance(role, str):
        value = role
    else:
        raise PromptBlockContractError(f"role must be a string or ExecutionType; got {type(role).__name__}")
    if value not in PROMPT_BLOCK_ROLE_VALUES:
        raise PromptBlockContractError(f"unknown role {value!r}; expected one of: {sorted(PROMPT_BLOCK_ROLE_VALUES)}")
    return value


def prompt_block_targets_runtime_agent(
    reg: Any,
    *,
    agent_name: str | None,
    role: ExecutionType | str | None = None,
) -> bool:
    """Return whether a prompt block registration targets the runtime agent.

    Dynamic blocks are identity-scoped: a block belongs to the agents named in
    ``agents`` (empty = every agent), plus — for configurable dynamic blocks —
    every user-created agent (no code implementation class). ``agents`` on a
    configurable dynamic block is therefore the code-agent default assignment;
    per-agent prompt configs own the durable selection.

    ``roles`` is a static-block-only axis matching the agent's class kind
    (``@agent`` vs ``@sub_agent``); class kind never varies with execution
    position, so the same agent renders the same static blocks as conversation
    root and as a delegated child.
    """
    if agent_name is None:
        return True

    agents = getattr(reg, "agents", []) or []
    roles = getattr(reg, "roles", []) or []
    if not agents and not roles:
        return True
    if agents and agent_name in agents:
        return True

    if getattr(reg, "block_type", None) == "dynamic":
        if not getattr(reg, "configurable", False):
            return False
        from framework.agents.agent_factory import (  # noqa: PLC0415  # LAYER-1: cycle via framework.agents.agent_factory
            AgentFactory,
        )

        AgentFactory.ensure_implementations_registered()
        return not AgentFactory.is_registered(agent_name)

    if not roles:
        return False

    validated_role = validate_agent_execution_role(role)
    if validated_role is None:
        raise PromptBlockContractError(
            f"role is required to evaluate role-targeted prompt block {getattr(reg, 'name', '<unknown>')!r}"
        )
    return validated_role in roles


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

    validated = validate_unique_string_list(
        agents, list_label="prompt block agents", item_label="agent name", error=PromptBlockContractError
    )
    aliases = [agent_name for agent_name in validated if agent_name in UNSUPPORTED_PROMPT_BLOCK_AGENT_ALIASES]
    if aliases:
        raise PromptBlockContractError(
            f"prompt block agent alias {aliases[0]!r} is not supported; "
            "list exact agent names or omit agents to target all agents"
        )
    if known_agent_names is not None:
        unknown = [agent_name for agent_name in validated if agent_name not in known_agent_names]
        if unknown:
            raise PromptBlockContractError(f"unknown agent name {unknown[0]!r}")
    return validated


def validate_prompt_block_roles(
    roles: Any,
    *,
    allow_empty: bool = False,
) -> list[str]:
    """Validate exact ``roles`` values for prompt block targeting."""
    if roles is None:
        return []
    if isinstance(roles, list) and not roles:
        if allow_empty:
            return []
        raise PromptBlockContractError("prompt block ``roles=[]`` is ambiguous; omit roles to target all roles")
    if isinstance(roles, str):
        raise PromptBlockContractError(
            "prompt block ``roles`` must be list[str] | None; got str. "
            "Wrap single-role values in a list, e.g. roles=['sub_agent']."
        )
    if not isinstance(roles, list):
        raise PromptBlockContractError("prompt block ``roles`` must be list[str] | None")

    validated = validate_unique_string_list(
        roles, list_label="prompt block roles", item_label="role", error=PromptBlockContractError
    )
    unknown = [role for role in validated if role not in PROMPT_BLOCK_ROLE_VALUES]
    if unknown:
        raise PromptBlockContractError(
            f"unknown prompt block role {unknown[0]!r}; expected one of: {sorted(PROMPT_BLOCK_ROLE_VALUES)}"
        )
    return validated
