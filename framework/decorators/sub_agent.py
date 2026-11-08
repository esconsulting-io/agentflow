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

from config.settings import DEFAULT_TOOL_LLM_CONFIG
from framework.artifacts.defaults import normalize_progress_phrases
from framework.decorators.exceptions import InvalidAgentDefinitionError
from framework.decorators.tool import ApprovalConfigInput, _process_approval_config
from framework.llm.model_registry import build_llm_config
from framework.models.agent_models import AgentConfig
from framework.personalization import DEFAULT_SUB_AGENT_VERBOSITY


def sub_agent(
    cls: type | None = None,
    *,
    agent_id: str | None = None,
    name: str | None = None,
    label: str | None = None,
    description: str | None = None,
    parents: str | list[str] | None = None,
    input_model: type[BaseModel] | None = None,
    llm_config: dict[str, Any] | None = None,
    icon: str | None = None,
    icon_type: str | None = None,
    voice: str | None = None,
    style: str | None = None,
    verbosity: str | None = DEFAULT_SUB_AGENT_VERBOSITY,
    additional_context_for_prompt: dict[str, Any] | None = None,
    exclude_prompt_block_ids: tuple[str, ...] | list[str] = (),
    enable_reflection: bool = False,
    max_reflection_attempts: int | None = None,
    reflection_model: str | None = None,
    tenant_configurable_llm: bool = False,
    image_generation_model: str | None = None,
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

    ``tenant_configurable_llm`` opts a system sub-agent into tenant-owned
    ``llm_config`` updates that bootstrap preserves. ``exclude_prompt_block_ids``
    removes configurable blocks from seeded defaults while keeping them
    catalog-visible for tenant customization.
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
        if not isinstance(tenant_configurable_llm, bool):
            raise InvalidAgentDefinitionError(agent_name, "tenant_configurable_llm must be a boolean")

        from framework.content_layout import validate_agent_names

        parent_names = validate_agent_names(parents, field_name="parents", allow_single=True)

        try:
            valid_input_model = input_model is None or issubclass(input_model, BaseModel)
        except TypeError:
            valid_input_model = False
        if not valid_input_model:
            raise InvalidAgentDefinitionError(agent_name, "input_model must be a pydantic BaseModel subclass")

        approval_config = _process_approval_config(require_approval, agent_name)

        from framework.decorators._prompt_assembly import build_agent_config_kwargs

        config_kwargs = build_agent_config_kwargs(
            agent_name=agent_name,
            agent_description=agent_description,
            icon=icon,
            icon_type=icon_type,
            label=label,
            enable_reflection=enable_reflection,
            reflection_model=reflection_model,
            image_generation_model=image_generation_model,
            additional_context_for_prompt=additional_context_for_prompt,
            llm_config=build_llm_config(
                llm_config if llm_config is not None else {},
                defaults=DEFAULT_TOOL_LLM_CONFIG,
            ),
            max_reflection_attempts=max_reflection_attempts,
            voice=voice,
            style=style,
            verbosity=verbosity,
            agent_id=agent_id,
        )

        config_kwargs["tenant_configurable_llm"] = tenant_configurable_llm
        config_kwargs["exclude_prompt_block_ids"] = exclude_prompt_block_ids

        cls._agent_config = AgentConfig(**config_kwargs)

        if label is not None:
            cls._sub_agent_tool_label = label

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
