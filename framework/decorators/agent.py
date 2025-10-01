"""
Agent Decorator

A decorator for configuring regular Agent classes with common settings.

Usage:
    @agent(name="MasterAgent", description="Main orchestrator agent")
    class MasterAgent(Agent):
        pass

    @agent(name="HelperAgent", enable_planning=True, enable_retrieval=True)
    class HelperAgent(Agent):
        pass
"""

import inspect
from collections.abc import Callable
from typing import Any

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


# === Exceptions ===


class InvalidAgentDefinitionError(Exception):
    """Exception raised for invalid agent definitions."""

    def __init__(self, agent_name: str, message: str):
        super().__init__(f"Invalid agent definition for '{agent_name}': {message}")
        self.agent_name = agent_name


# === Main Decorator ===


def agent(
    cls: type | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    system_prompt: str | None = None,
    llm_config: dict[str, Any] | None = None,
    reasoning_effort: str | None = None,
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
    enable_reasoning: bool = False,
    reasoning_llm_config: dict[str, Any] | None = None,
    reasoning_prompt_template: str | None = None,
    enable_retrieval: bool = False,
    retrieval_config: dict[str, Any] | None = None,
    knowledge_bases: list[dict[str, Any]] | None = None,
) -> Callable:
    """
    Decorator to configure regular Agent classes with common settings.

    This decorator stores configuration on the class for later use during
    instantiation. It does NOT handle sub-agents (use @sub_agent for those).

    Args:
        cls: Class to decorate (when used without parentheses)
        name: Name of the agent (defaults to class name)
        description: Description of the agent's capabilities (defaults to docstring)
        system_prompt: System prompt for the agent
        llm_config: Configuration for the LLM (model, temperature, etc.)
        reasoning_effort: Default reasoning effort for this agent (minimal, low, medium, high)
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
        enable_reasoning: Enable thinking steps between tool calls
        reasoning_llm_config: LLM config for reasoning phase
        reasoning_prompt_template: Custom prompt for reasoning
        enable_retrieval: Enable retrieval (knowledge base auto-search)
        retrieval_config: Configuration for retrieval phase
        knowledge_bases: List of knowledge base configs for retrieval

    Returns:
        The decorated class with _agent_config attribute

    Raises:
        InvalidAgentDefinitionError: If the class doesn't inherit from Agent
    """

    def decorator(cls: type) -> type:
        # Import here to avoid circular imports
        from framework.agents.agent import Agent

        # Extract defaults from class if not provided
        agent_name = name or cls.__name__
        agent_description = description

        # Extract description from docstring if not provided
        if agent_description is None:
            docstring = inspect.getdoc(cls)
            if docstring:
                # Use first line of docstring as description
                agent_description = docstring.split("\n")[0].strip()
            else:
                agent_description = f"Agent: {agent_name}"

        # Validate that the class inherits from Agent (not SubAgent)
        if not issubclass(cls, Agent):
            raise InvalidAgentDefinitionError(agent_name, f"Class '{cls.__name__}' must inherit from Agent")

        # Check if it's trying to use @agent on a SubAgent
        from framework.agents.sub_agent import SubAgent

        if issubclass(cls, SubAgent):
            raise InvalidAgentDefinitionError(
                agent_name,
                f"Class '{cls.__name__}' inherits from SubAgent. Use @sub_agent decorator instead.",
            )

        # Store configuration on the class
        config = {
            "name": agent_name,
            "description": agent_description,
            "agent_type": "agent",
            "system_prompt": system_prompt,
            "examples": examples,
            "icon": icon,
            "agent_class": cls,
            "enable_planning": enable_planning,
            "planning_llm_config": planning_llm_config,
            "planning_prompt_template": planning_prompt_template,
            "planning_max_thought_steps": planning_max_thought_steps,
            "custom_instructions": custom_instructions,
            "additional_context_for_prompt": additional_context_for_prompt,
            "enable_reflection": enable_reflection,
            "reflection_llm_config": reflection_llm_config,
            "reflection_prompt_template": reflection_prompt_template,
            "max_reflection_attempts": max_reflection_attempts,
            "enable_reasoning": enable_reasoning,
            "reasoning_llm_config": reasoning_llm_config,
            "reasoning_prompt_template": reasoning_prompt_template,
            "enable_retrieval": enable_retrieval,
            "retrieval_config": retrieval_config,
            "knowledge_bases": knowledge_bases,
        }

        # Only include llm_config if provided (so Pydantic defaults work)
        if llm_config is not None:
            config["llm_config"] = llm_config
        
        # Only include LLM generation parameters if provided (so defaults work)
        if reasoning_effort is not None:
            config["reasoning_effort"] = reasoning_effort
        if max_tokens is not None:
            config["max_tokens"] = max_tokens
        if top_p is not None:
            config["top_p"] = top_p
        if frequency_penalty is not None:
            config["frequency_penalty"] = frequency_penalty
        if presence_penalty is not None:
            config["presence_penalty"] = presence_penalty

        # Store the configuration on the class
        cls._agent_config = config  # type: ignore

        logger.debug(f"Enhanced Agent class '{cls.__name__}' with name '{agent_name}'")

        return cls

    # Handle both @agent and @agent() syntax
    if cls is None:
        # Called with parentheses: @agent() or @agent(name="...")
        return decorator
    else:
        # Called without parentheses: @agent
        return decorator(cls)


# === Utility Functions ===


def get_agent_config(cls: type) -> dict[str, Any] | None:
    """Get the agent configuration from a decorated class."""
    return getattr(cls, "_agent_config", None)


def is_agent_class(cls: type) -> bool:
    """Check if a class is decorated with @agent."""
    return hasattr(cls, "_agent_config") and getattr(cls, "_agent_config", {}).get("agent_type") == "agent"


def get_agent_name(cls: type) -> str | None:
    """Get the agent name from a decorated class."""
    config = get_agent_config(cls)
    return config.get("name") if config else None


def get_agent_type(cls: type) -> str | None:
    """Get the agent type from a decorated class."""
    config = get_agent_config(cls)
    return config.get("agent_type") if config else None
