"""
Shared validation helpers for prompt configuration payloads.
"""

from __future__ import annotations

from collections.abc import Collection
import re
from typing import Any, Literal, cast, get_args

from agentflow_core.utils.prompt_errors import PromptBlockContractError
from agentflow_core.utils.validation import validate_unique_string_list

PromptMessage = Literal["system", "user"]


PromptMode = Literal["cached", "real_time"]


PromptScope = Literal["conversation", "turn"]


def default_prompt_block_message(scope: PromptScope) -> PromptMessage:
    """Return the default message placement for a validated prompt-block scope."""
    return "user" if scope == "turn" else "system"


def default_prompt_block_mode(scope: PromptScope) -> PromptMode:
    """Return the default freshness mode for a validated prompt-block scope."""
    return "real_time" if scope == "turn" else "cached"


_VALID_MESSAGES: frozenset[str] = frozenset(get_args(PromptMessage))


_VALID_MODES: frozenset[str] = frozenset(get_args(PromptMode))


_VALID_SCOPES: frozenset[str] = frozenset(get_args(PromptScope))


_PROMPT_BLOCK_TAG_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


_CONTEXT_SURFACE_PROMPT_BLOCK_NAMES = frozenset({"request_context", "system_reminders", "system_events"})


def validate_prompt_mode(value: str | None, *, default: PromptMode) -> PromptMode:
    """Validate prompt block mode values."""
    if value is None:
        return default
    if value not in _VALID_MODES:
        raise PromptBlockContractError(f"Invalid prompt block mode {value!r}. Expected one of: {sorted(_VALID_MODES)}")
    return cast(PromptMode, value)


def validate_prompt_block_placement(
    *,
    scope: Any,
    message: Any,
    block_name: str | None = None,
) -> None:
    """Reject prompt-block placement metadata that has no stable routing semantics."""
    target = f" for block {block_name!r}" if block_name else ""
    if scope not in _VALID_SCOPES:
        raise PromptBlockContractError(
            f"Invalid prompt block scope {scope!r}{target}. Expected one of: {sorted(_VALID_SCOPES)}"
        )
    if message not in _VALID_MESSAGES:
        raise PromptBlockContractError(
            f"Invalid prompt block message {message!r}{target}. Expected one of: {sorted(_VALID_MESSAGES)}"
        )
    if scope == "turn" and message == "system":
        raise PromptBlockContractError("prompt block message must be 'user' when scope is 'turn'" + target)


def validate_prompt_block_name(name: str) -> str:
    """Validate a prompt block name: an XML-tag-compatible slug that is not a reserved context surface."""
    if not isinstance(name, str):
        raise PromptBlockContractError("prompt block name must be a string")
    if not name:
        raise PromptBlockContractError("prompt block name cannot be empty")
    if name != name.strip():
        raise PromptBlockContractError("prompt block name cannot contain leading or trailing whitespace")
    if name in _CONTEXT_SURFACE_PROMPT_BLOCK_NAMES:
        raise PromptBlockContractError(f"Prompt block name {name!r} is reserved for a context surface envelope")
    if not _PROMPT_BLOCK_TAG_RE.fullmatch(name):
        raise PromptBlockContractError(
            f"Invalid prompt block name {name!r}. Names must be XML-tag-compatible "
            "lowercase letters, digits, and underscores, and may not start with a digit."
        )
    return name


def validate_prompt_tags(tags: Any) -> list[str]:
    """Validate exact public prompt block tag lists."""
    if tags is None:
        return []
    return validate_unique_string_list(
        tags, list_label="prompt block tags", item_label="prompt block tag", error=PromptBlockContractError
    )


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


def validate_prompt_block_ids(value: Any, *, field_name: str = "prompt block IDs") -> list[str]:
    return validate_unique_string_list(
        value, list_label=field_name, item_label=field_name, error=PromptBlockContractError
    )
