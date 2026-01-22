"""
Agent decorator for configuring Agent classes with common settings.
@agent(name="MyAgent", description="...", enable_planning=True, ...)
"""
import inspect
from collections.abc import Callable
from typing import Any, TYPE_CHECKING

from framework.decorators.exceptions import InvalidAgentDefinitionError
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AgentConfig, PlanningConfig, ReflectionConfig

if TYPE_CHECKING:
    from framework.agents.agent import Agent
    from framework.agents.sub_agent import SubAgent

logger = get_logger()


# === Main Decorator ===
def agent(
    cls: type | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    system_prompt: str | None = None,
    llm_config: dict[str, Any] | None = None,
    max_tokens: int | None = None,
    top_p: float | None = None,
    frequency_penalty: float | None = None,
    presence_penalty: float | None = None,
    examples: list[dict[str, Any]] | None = None,
    icon: str | None = None,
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
        examples: List of example interactions showing how the agent should behave
        icon: Optional UI icon identifier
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
            if docstring:
                agent_description = docstring.split("\n")[0].strip()
            else:
                agent_description = f"Agent: {agent_name}"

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

        # Build AgentConfig instance with all provided values
        config_kwargs: dict[str, Any] = {
            "name": agent_name,
            "description": agent_description,
            "agent_type": "agent",
            "system_prompt": system_prompt,
            "examples": examples,
            "icon": icon,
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
        if knowledge_bases is not None:
            # Convert list of dicts to list of names if needed
            config_kwargs["knowledge_bases"] = (
                [kb if isinstance(kb, str) else kb.get("name", "") for kb in knowledge_bases]
                if knowledge_bases else None
            )

        # Create AgentConfig instance (validates at decoration time)
        cls._agent_config = AgentConfig(**config_kwargs)
        return cls

    if cls is None:
        return decorator
    else:
        return decorator(cls)

def get_agent_config(cls: type) -> AgentConfig | None:
    """Get the AgentConfig from a decorated class."""
    config = getattr(cls, "_agent_config", None)
    # Handle both old dict format (for backward compatibility) and new AgentConfig
    if config is None:
        return None
    if isinstance(config, AgentConfig):
        return config
    # Legacy dict format - convert to AgentConfig
    if isinstance(config, dict):
        allowed = set(AgentConfig.model_fields.keys())
        return AgentConfig(**{k: v for k, v in config.items() if k in allowed})
    return None


def is_agent_class(cls: type) -> bool:
    """Check if a class is decorated with @agent."""
    config = get_agent_config(cls)
    return config is not None and config.agent_type == "agent"


def get_agent_name(cls: type) -> str | None:
    """Get the agent name from a decorated class."""
    config = get_agent_config(cls)
    return config.name if config else None


def get_agent_type(cls: type) -> str | None:
    """Get the agent type from a decorated class."""
    config = get_agent_config(cls)
    return config.agent_type if config else None
