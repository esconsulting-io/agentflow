"""
Agent decorator for configuring Agent classes with common settings.
@agent(name="MyAgent", description="...", enable_planning=True, ...)
"""

from collections.abc import Callable
import inspect
from typing import Any

from framework.decorators.exceptions import InvalidAgentDefinitionError
from framework.models.agent_models import AgentConfig, PlanningConfig, ReflectionConfig


# === Main Decorator ===
def agent(
    cls: type | None = None,
    *,
    agent_id: str | None = None,
    name: str | None = None,
    description: str | None = None,
    system_prompt: str | None = None,
    role: str | None = None,
    blocks: list[str] | None = None,
    block_overrides: dict[str, dict[str, Any]] | None = None,
    llm_config: dict[str, Any] | None = None,
    max_tokens: int | None = None,
    top_p: float | None = None,
    frequency_penalty: float | None = None,
    presence_penalty: float | None = None,
    icon: str | None = None,
    icon_type: str | None = None,
    label: str | None = None,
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
    enable_retrieval: bool = False,
    retrieval_config: dict[str, Any] | None = None,
    knowledge_bases: list[dict[str, Any]] | None = None,
) -> Callable:
    """
    Decorator to configure regular Agent classes with common settings.

    This decorator stores an AgentConfig instance on the class for later use
    during instantiation. It does NOT handle sub-agents (use @sub_agent for those).

    Args:
        cls: Class to decorate (when used without parentheses)
        name: Name of the agent (defaults to class name)
        description: Description of the agent's capabilities (defaults to docstring)
        system_prompt: System prompt for the agent
        llm_config: Configuration for the LLM (model, temperature, etc.)
        max_tokens: Maximum output tokens for this agent
        top_p: Nucleus sampling parameter (0.0 to 1.0)
        frequency_penalty: Repetition penalty (-2.0 to 2.0)
        presence_penalty: Topic diversity penalty (-2.0 to 2.0)
        icon: Optional UI icon identifier
        icon_type: Icon type (heroicon, custom, provider, emoji, url)
        label: Optional human-readable UI label for display metadata
        enable_planning: Enable pre-run planning phase
        planning_llm_config: LLM config for planning phase
        planning_prompt_template: Custom prompt for planning
        planning_max_thought_steps: Max steps for planning output
        custom_instructions: Agent-specific instructions for system prompt
        additional_context_for_prompt: Structured context for system prompt
        enable_reflection: Enable post-response self-reflection
        reflection_llm_config: LLM config for reflection phase
        reflection_prompt_template: Custom prompt for reflection
        max_reflection_attempts: Max reflection attempts
        enable_retrieval: Enable retrieval (knowledge base auto-search)
        retrieval_config: Configuration for retrieval phase
        knowledge_bases: List of knowledge base configs for retrieval

    Returns:
        The decorated class with _agent_config attribute (AgentConfig instance)

    Raises:
        InvalidAgentDefinitionError: If the class doesn't inherit from Agent
    """

    def decorator(cls: type) -> type:
        # Import here to avoid circular imports at module load time
        from framework.agents.agent import Agent
        from framework.agents.sub_agent import SubAgent

        agent_name = name or cls.__name__
        agent_description = description

        if agent_description is None:
            docstring = inspect.getdoc(cls)
            agent_description = docstring.split("\n")[0].strip() if docstring else f"Agent: {agent_name}"

        if not issubclass(cls, Agent):
            raise InvalidAgentDefinitionError(agent_name, f"Class '{cls.__name__}' must inherit from Agent")

        if issubclass(cls, SubAgent):
            raise InvalidAgentDefinitionError(
                agent_name,
                f"Class '{cls.__name__}' inherits from SubAgent. Use @sub_agent decorator instead.",
            )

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
        if planning_config_obj is not None:
            config_kwargs["planning_config"] = planning_config_obj
        if reflection_config_obj is not None:
            config_kwargs["reflection_config"] = reflection_config_obj
        if retrieval_config is not None:
            config_kwargs["retrieval_config"] = retrieval_config
        if knowledge_bases is not None:
            # Convert list of dicts to list of names if needed
            config_kwargs["knowledge_bases"] = (
                [kb if isinstance(kb, str) else kb.get("name", "") for kb in knowledge_bases]
                if knowledge_bases
                else None
            )

        if agent_id is not None:
            config_kwargs["agent_id"] = agent_id

        # Create AgentConfig instance (validates at decoration time)
        cls._agent_config = AgentConfig(**config_kwargs)
        cls._agent_label = label

        if planning_max_thought_steps is not None:
            cls._planning_max_thought_steps = planning_max_thought_steps

        return cls

    if cls is None:
        return decorator
    else:
        return decorator(cls)


def get_agent_config(cls: type) -> AgentConfig | None:
    """Get the AgentConfig from a decorated class."""
    config = getattr(cls, "_agent_config", None)
    if isinstance(config, AgentConfig):
        return config
    return None


def is_agent_class(cls: type) -> bool:
    """Check if a class is decorated with @agent."""
    config = get_agent_config(cls)
    return config is not None


def get_agent_name(cls: type) -> str | None:
    """Get the agent name from a decorated class."""
    config = get_agent_config(cls)
    return config.name if config else None
