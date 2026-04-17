"""
Sub-agent decorator for configuring SubAgent classes with tool capabilities.
@sub_agent(name="ResearchAgent", agent=MAIN_AGENT_NAME, ...)

Note: With DB-first architecture, the `agent` parameter (parent agent names) is
used by seed scripts to populate agent_subagents. No in-memory registration
occurs at decoration time.
"""

from collections.abc import Callable
import inspect
from typing import Any

from framework.decorators.exceptions import InvalidAgentDefinitionError
from framework.decorators.tool import _process_approval_config
from framework.models.agent_models import AgentConfig, PlanningConfig, ReflectionConfig


def sub_agent(
    cls: type | None = None,
    *,
    agent_id: str | None = None,
    name: str | None = None,
    label: str | None = None,
    description: str | None = None,
    agent: str | list[str] | None = None,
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
    planning_llm_config: dict[str, Any] | None = None,
    planning_prompt_template: str | None = None,
    planning_max_thought_steps: int | None = None,
    custom_instructions: str | None = None,
    additional_context_for_prompt: dict[str, Any] | None = None,
    enable_reflection: bool = False,
    reflection_llm_config: dict[str, Any] | None = None,
    reflection_prompt_template: str | None = None,
    max_reflection_attempts: int | None = None,
    sub_agent_tool_context_description: str | None = None,
    enable_retrieval: bool = False,
    retrieval_config: dict[str, Any] | None = None,
    knowledge_bases: list[dict[str, Any]] | None = None,
    require_approval: bool = False,
) -> Callable:
    """
    Decorator to configure a SubAgent class. Validates SubAgent inheritance, builds an
    AgentConfig, and stores it as cls._agent_config. The `agent` parameter (parent
    agent names) is stored as cls._parent_agent_names for seed scripts to populate
    agent_subagents.

    Raises:
        InvalidAgentDefinitionError: If the class doesn't inherit from SubAgent
    """

    def decorator(cls: type) -> type:
        # Import here to avoid circular imports at module load time
        from framework.agents.sub_agent import SubAgent

        agent_name = name or cls.__name__
        agent_description = description
        if agent_description is None:
            docstring = inspect.getdoc(cls)
            agent_description = docstring.split("\n")[0].strip() if docstring else f"Sub-agent: {agent_name}"

        if not issubclass(cls, SubAgent):
            raise InvalidAgentDefinitionError(agent_name, f"Class '{cls.__name__}' must inherit from SubAgent")

        if isinstance(agent, str):
            parent_agents_list = [agent]
        elif isinstance(agent, list):
            parent_agents_list = agent
        else:
            parent_agents_list = []

        approval_config = _process_approval_config(require_approval, agent_name)

        # Build capability configs if parameters provided
        planning_config_obj = None
        if planning_llm_config or planning_prompt_template:
            planning_config_obj = PlanningConfig(
                llm_config=planning_llm_config or {},
                prompt_template=planning_prompt_template,
            )

        reflection_config_obj = None
        if reflection_llm_config or reflection_prompt_template or max_reflection_attempts:
            reflection_config_obj = ReflectionConfig(
                llm_config=reflection_llm_config or {},
                prompt_template=reflection_prompt_template,
                max_attempts=max_reflection_attempts or 3,
            )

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
            "enable_retrieval": enable_retrieval,
            "custom_instructions": custom_instructions,
            "additional_context": additional_context_for_prompt,
        }

        # Add optional fields only if provided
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
        if retrieval_config is not None:
            config_kwargs["retrieval_config"] = retrieval_config
        if planning_config_obj is not None:
            config_kwargs["planning_config"] = planning_config_obj
        if reflection_config_obj is not None:
            config_kwargs["reflection_config"] = reflection_config_obj
        if knowledge_bases:
            config_kwargs["knowledge_bases"] = [
                kb if isinstance(kb, str) else kb.get("name", "") for kb in knowledge_bases
            ]

        if agent_id is not None:
            config_kwargs["agent_id"] = agent_id

        # Create AgentConfig instance (validates at decoration time)
        agent_config = AgentConfig(**config_kwargs)
        cls._agent_config = agent_config

        # Optional: allow tool wrapper / UI to show richer context for this sub-agent tool.
        # Stored on the class so it can be surfaced by AgentFactory/tool wrapping later.
        if sub_agent_tool_context_description is not None:
            cls._sub_agent_tool_context_description = sub_agent_tool_context_description

        # Optional: user-facing label for sub-agent when exposed as a tool.
        if label is not None:
            cls._sub_agent_tool_label = label
            cls._agent_label = label

        # Optional: planning wrapper can use this to cap planning verbosity.
        # Stored on the class since it's not part of AgentConfig/PlanningConfig.
        if planning_max_thought_steps is not None:
            cls._planning_max_thought_steps = planning_max_thought_steps

        # Store approval config separately (not part of AgentConfig)
        if approval_config is not None:
            cls._approval_config = approval_config

        if parent_agents_list:
            cls._parent_agent_names = parent_agents_list

        return cls

    if cls is None:
        return decorator
    else:
        return decorator(cls)
