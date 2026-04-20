"""
Agent decorator for configuring Agent classes with common settings.
@agent(name="MyAgent", description="...", enable_planning=True, ...)
"""

from collections.abc import Callable
import inspect
from typing import Any

from framework.decorators.exceptions import InvalidAgentDefinitionError
from framework.models.agent_models import AgentConfig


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
    custom_instructions: str | None = None,
    additional_context_for_prompt: dict[str, Any] | None = None,
    enable_reflection: bool = False,
    max_reflection_attempts: int | None = None,
) -> Callable:
    """
    Decorator to configure regular Agent classes with common settings.

    Stores an AgentConfig instance on the class for later use during
    instantiation. It does NOT handle sub-agents (use @sub_agent for those).
    """

    def decorator(cls: type) -> type:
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
        if agent_id is not None:
            config_kwargs["agent_id"] = agent_id

        cls._agent_config = AgentConfig(**config_kwargs)
        cls._agent_label = label

        return cls

    if cls is None:
        return decorator
    return decorator(cls)


def get_agent_config(cls: type) -> AgentConfig | None:
    """Get the AgentConfig from a decorated class."""
    config = getattr(cls, "_agent_config", None)
    if isinstance(config, AgentConfig):
        return config
    return None


def is_agent_class(cls: type) -> bool:
    """Check if a class is decorated with @agent."""
    return get_agent_config(cls) is not None


def get_agent_name(cls: type) -> str | None:
    """Get the agent name from a decorated class."""
    config = get_agent_config(cls)
    return config.name if config else None
