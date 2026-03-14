"""
Sub-agent decorator for configuring SubAgent classes with tool capabilities.
@sub_agent(name="ResearchAgent", master_agents=["MainAgent"], ...)

Note: With DB-first architecture, master_agents parameter is used by seed scripts
to populate agent_subagents table. No in-memory registration occurs at decoration time.
"""

import inspect
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from framework.decorators.exceptions import InvalidAgentDefinitionError
from framework.decorators.tool import _process_approval_config
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AgentConfig, PlanningConfig, ReflectionConfig

if TYPE_CHECKING:
    pass

logger = get_logger()


def sub_agent(
    cls: type | None = None,
    *,
    name: str | None = None,
    label: str | None = None,
    description: str | None = None,
    master_agents: str | list[str] | None = None,
    system_prompt: str | None = None,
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
    Decorator to enhance a SubAgent class with tool capabilities.

    This decorator validates inheritance from SubAgent and stores an AgentConfig
    instance for later use during instantiation. The master_agents parameter is
    stored for use by seed scripts to populate the agent_subagents table.

    Args:
        cls: Class to decorate (when used without parentheses)
        name: Name of the sub-agent (defaults to class name)
        label: UI-friendly display label for sub-agent tool usage (defaults to name)
        description: Description of the sub-agent's capabilities (defaults to docstring)
        master_agents: Master agent name(s) - used by seed scripts to create relationships
        system_prompt: System prompt for the sub-agent
        llm_config: Configuration for the LLM (model, temperature, etc.)
        reasoning_effort: Default reasoning effort for this sub-agent (minimal, low, medium, high)
        max_tokens: Maximum output tokens for this sub-agent
        top_p: Nucleus sampling parameter (0.0 to 1.0)
        frequency_penalty: Repetition penalty (-2.0 to 2.0)
        presence_penalty: Topic diversity penalty (-2.0 to 2.0)
        icon: Optional UI icon identifier
        icon_type: Icon type (heroicon, custom, emoji, url)
        enable_planning: Enable pre-run planning phase
        planning_llm_config: LLM config for planning phase
        planning_prompt_template: Custom prompt for planning
        planning_max_thought_steps: Max steps for planning output
        custom_instructions: Sub-agent-specific instructions for system prompt
        additional_context_for_prompt: Structured context for system prompt
        enable_reflection: Enable post-response self-reflection
        reflection_llm_config: LLM config for reflection phase
        reflection_prompt_template: Custom prompt for reflection
        max_reflection_attempts: Max reflection attempts
        sub_agent_tool_context_description: Description for sub-agent tool context
        enable_retrieval: Enable retrieval (knowledge base auto-search)
        retrieval_config: Configuration for retrieval phase
        knowledge_bases: List of knowledge base configs for retrieval
        require_approval: Whether sub-agent requires user approval before execution.

    Returns:
        The decorated class with _agent_config attribute (AgentConfig instance)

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

        master_agents_list = (
            (
                [master_agents]
                if isinstance(master_agents, str)
                else master_agents
                if isinstance(master_agents, list)
                else []
            )
            if master_agents
            else []
        )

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

        # Build AgentConfig instance with all provided values
        config_kwargs: dict[str, Any] = {
            "name": agent_name,
            "description": agent_description,
            "system_prompt": system_prompt,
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
        if knowledge_bases is not None:
            # Convert list of dicts to list of names if needed
            config_kwargs["knowledge_bases"] = (
                [kb if isinstance(kb, str) else kb.get("name", "") for kb in knowledge_bases]
                if knowledge_bases
                else None
            )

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

        if master_agents_list:
            # Store registration info (used by seed scripts to populate agent_subagents table)
            cls._sub_agent_registration = {
                "registration_type": "sub_agent",
                "sub_agent_class": cls,
                "target_master_agent_names": master_agents_list,
                "agent_config": agent_config.model_dump(),
                "is_sub_agent_class": True,
            }

        return cls

    if cls is None:
        return decorator
    else:
        return decorator(cls)


def get_sub_agent_config(cls: type) -> AgentConfig | None:
    """Get the AgentConfig from a decorated sub-agent class."""
    config = getattr(cls, "_agent_config", None)
    if isinstance(config, AgentConfig):
        return config
    return None


def is_sub_agent_class(cls: type) -> bool:
    """Check if a class is decorated with @sub_agent."""
    # Import here to avoid circular imports at module load time
    from framework.agents.sub_agent import SubAgent

    config = get_sub_agent_config(cls)
    return config is not None and issubclass(cls, SubAgent)
