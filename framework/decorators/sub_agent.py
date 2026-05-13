"""
Sub-agent decorator for configuring SubAgent classes with tool capabilities.
@sub_agent(name="ResearchAgent", parents=[MAIN_AGENT_NAME], ...)

Note: With DB-first architecture, the `parents` parameter is used by bootstrap
to populate agent_subagents. No in-memory registration occurs at decoration
time.
"""

from collections.abc import Callable
import inspect
from typing import Any

from pydantic import BaseModel

from framework.artifacts.defaults import normalize_progress_phrases
from framework.decorators.exceptions import InvalidAgentDefinitionError
from framework.decorators.tool import ApprovalConfigInput, _process_approval_config
from framework.models.agent_models import AgentConfig


def sub_agent(
    cls: type | None = None,
    *,
    agent_id: str | None = None,
    name: str | None = None,
    label: str | None = None,
    description: str | None = None,
    parents: str | list[str] | None = None,
    input_model: type[BaseModel] | None = None,
    system_prompt: str | None = None,
    role: str | None = None,
    blocks: list[str] | None = None,
    block_overrides: dict[str, dict[str, Any]] | None = None,
    llm_config: dict[str, Any] | None = None,
    reasoning_effort: str | None = None,
    max_tokens: int | None = None,
    top_p: float | None = None,
    frequency_penalty: float | None = None,
    presence_penalty: float | None = None,
    icon: str | None = None,
    icon_type: str | None = None,
    enable_planning: bool = False,
    voice: str | None = None,
    style: str | None = None,
    custom_instructions: str | None = None,
    additional_context_for_prompt: dict[str, Any] | None = None,
    enable_reflection: bool = False,
    max_reflection_attempts: int | None = None,
    require_approval: ApprovalConfigInput = False,
    evictable: bool | None = None,
    progress_updates: tuple[Any, ...] | list[Any] = (),
    progress_update_interval_seconds: float = 4.0,
    randomize_progress: bool = False,
) -> Callable:
    """
    Decorator to configure a SubAgent class. Validates SubAgent inheritance,
    builds an AgentConfig, and stores it as cls._agent_config. The `parents`
    parameter is stored as cls._parent_agent_names for bootstrap to populate
    agent_subagents.
    """

    def decorator(cls: type) -> type:
        from framework.agents.sub_agent import SubAgent

        agent_name = name or cls.__name__
        agent_description = description
        if agent_description is None:
            docstring = inspect.getdoc(cls)
            agent_description = docstring.split("\n")[0].strip() if docstring else f"Sub-agent: {agent_name}"

        if not issubclass(cls, SubAgent):
            raise InvalidAgentDefinitionError(agent_name, f"Class '{cls.__name__}' must inherit from SubAgent")

        from framework.content_layout import normalize_agents

        parent_names = normalize_agents(parents)

        try:
            valid_input_model = input_model is None or issubclass(input_model, BaseModel)
        except TypeError:
            valid_input_model = False
        if not valid_input_model:
            raise InvalidAgentDefinitionError(agent_name, "input_model must be a pydantic BaseModel subclass")

        approval_config = _process_approval_config(require_approval, agent_name)

        from framework.decorators._prompt_assembly import build_system_prompt_from_decorator

        resolved_system_prompt = build_system_prompt_from_decorator(
            agent_name=agent_name,
            system_prompt=system_prompt,
            role=role,
            blocks=blocks,
            block_overrides=block_overrides,
        )

        config_kwargs: dict[str, Any] = {
            "name": agent_name,
            "description": agent_description,
            "system_prompt": resolved_system_prompt,
            "icon": icon,
            "icon_type": icon_type or "heroicon",
            "enable_planning": enable_planning,
            "enable_reflection": enable_reflection,
            "custom_instructions": custom_instructions,
            "additional_context": additional_context_for_prompt,
        }

        if llm_config is not None:
            config_kwargs["llm_config"] = llm_config
        if reasoning_effort is not None:
            config_kwargs["reasoning_effort"] = reasoning_effort
        if max_tokens is not None:
            config_kwargs["max_tokens"] = max_tokens
        if top_p is not None:
            config_kwargs["top_p"] = top_p
        if frequency_penalty is not None:
            config_kwargs["frequency_penalty"] = frequency_penalty
        if presence_penalty is not None:
            config_kwargs["presence_penalty"] = presence_penalty
        if max_reflection_attempts is not None:
            config_kwargs["max_reflection_attempts"] = max_reflection_attempts
        if voice is not None:
            config_kwargs["voice"] = voice
        if style is not None:
            config_kwargs["style"] = style
        if agent_id is not None:
            config_kwargs["id"] = agent_id

        cls._agent_config = AgentConfig(**config_kwargs)

        if label is not None:
            cls._sub_agent_tool_label = label
            cls._agent_label = label

        if approval_config is not None:
            cls._approval_config = approval_config

        cls._parent_agent_names = parent_names
        if input_model is not None:
            cls._sub_agent_input_model = input_model

        cls._sub_agent_evictable = bool(evictable) if evictable is not None else True
        from framework.registry import tool_registry

        tool_registry.register_sub_agent_evictability(agent_name, cls._sub_agent_evictable)

        # Declarative inline progress copy — surfaced by ``SubAgent._do``
        # while the per-turn loop runs. Normalized once at decoration time so
        # construction-time validation errors fire at import.
        if progress_update_interval_seconds <= 0:
            raise ValueError(
                f"@sub_agent {agent_name!r} progress_update_interval_seconds must be greater than zero; "
                f"got {progress_update_interval_seconds!r}"
            )
        cls._sub_agent_progress_phrases = normalize_progress_phrases(
            progress_updates, owner_label=f"@sub_agent {agent_name!r}"
        )
        cls._sub_agent_progress_interval = float(progress_update_interval_seconds)
        cls._sub_agent_progress_randomize = bool(randomize_progress)

        return cls

    if cls is None:
        return decorator
    return decorator(cls)
