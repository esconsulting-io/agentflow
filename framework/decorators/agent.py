"""
Agent Decorator

A clean, simple decorator for configuring agent classes with their
capabilities and settings.

Usage:
    @agent
    class MyAgent(BaseAgent):
        pass
    
    @agent(
        name="ResearchAgent",
        description="Specialized research agent",
        enable_planning=True,
        enable_reflection=True
    )
    class ResearchAgent(BaseAgent):
        pass
"""

import inspect
from typing import Any, Dict, List, Optional, Callable, Type, TYPE_CHECKING

from ..streaming.enhanced_logger import get_logger

if TYPE_CHECKING:
    from ..agents.agent import Agent

logger = get_logger()


# === Exceptions ===

class InvalidAgentDefinitionError(Exception):
    """Exception raised for invalid agent definitions."""
    
    def __init__(self, agent_name: str, message: str):
        super().__init__(f"Invalid agent definition for '{agent_name}': {message}")
        self.agent_name = agent_name


# === Main Decorator ===

def agent(
    cls: Optional[Type] = None,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    system_prompt: Optional[str] = None,
    llm_config: Optional[Dict[str, Any]] = None,
    examples: Optional[List[Dict[str, Any]]] = None,
    icon: Optional[str] = None,
    enable_planning: bool = False,
    planning_llm_config: Optional[Dict[str, Any]] = None,
    planning_prompt_template: Optional[str] = None,
    planning_max_thought_steps: Optional[int] = None,
    custom_instructions: Optional[str] = None,
    additional_context_for_prompt: Optional[Dict[str, Any]] = None,
    enable_reflection: bool = False,
    reflection_llm_config: Optional[Dict[str, Any]] = None,
    reflection_prompt_template: Optional[str] = None,
    max_reflection_attempts: Optional[int] = None,
    enable_reasoning: bool = False,
    reasoning_llm_config: Optional[Dict[str, Any]] = None,
    reasoning_prompt_template: Optional[str] = None,
    sub_agent_tool_context_description: Optional[str] = None,
    enable_retrieval: bool = False,
    retrieval_config: Optional[Dict[str, Any]] = None,
    knowledge_bases: Optional[List[Dict[str, Any]]] = None
) -> Callable:
    """
    Decorator to configure an agent class.
    
    This decorator stores configuration on the class for later use during 
    instantiation. It ensures the decorated class inherits from BaseAgent.
    
    Args:
        cls: Class to decorate (when used without parentheses)
        name: Name of the agent (defaults to class name)
        description: Description of the agent's capabilities (defaults to docstring)
        system_prompt: System prompt for the agent
        llm_config: Configuration for the LLM (model, temperature, etc.)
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
        sub_agent_tool_context_description: Description for sub-agent tool context
        enable_retrieval: Enable retrieval (knowledge base auto-search)
        retrieval_config: Configuration for retrieval phase
        knowledge_bases: List of knowledge base configs for retrieval
    
    Returns:
        The decorated class with _agent_config attribute
    
    Raises:
        InvalidAgentDefinitionError: If the class doesn't inherit from BaseAgent
    """
    
    def decorator(cls: Type) -> Type:
        # Import here to avoid circular import - use new Agent class
        from ..agents.agent import Agent
        
        # Extract defaults from class if not provided
        agent_name = name or cls.__name__
        agent_description = description
        
        # Extract description from docstring if not provided
        if agent_description is None:
            docstring = inspect.getdoc(cls)
            if docstring:
                # Use first line of docstring as description
                agent_description = docstring.split('\n')[0].strip()
            else:
                agent_description = f"Agent: {agent_name}"
        
        # Validate that the class inherits from Agent
        if not issubclass(cls, Agent):
            raise InvalidAgentDefinitionError(
                agent_name,
                f"Class '{cls.__name__}' must inherit from Agent"
            )
        
        # Store configuration on the class
        config = {
            "name": agent_name,
            "description": agent_description,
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
            "sub_agent_tool_context_description": sub_agent_tool_context_description,
            "enable_retrieval": enable_retrieval,
            "retrieval_config": retrieval_config,
            "knowledge_bases": knowledge_bases,
        }
        
        # Only include llm_config if provided (so Pydantic defaults work)
        if llm_config is not None:
            config["llm_config"] = llm_config
        
        # Store the configuration on the class
        cls._agent_config = config  # type: ignore
        
        logger.debug(f"Configured agent class '{cls.__name__}' with name '{agent_name}'")
        
        return cls
    
    # Handle both @agent and @agent() syntax
    if cls is None:
        # Called with parentheses: @agent() or @agent(name="...")
        return decorator
    else:
        # Called without parentheses: @agent
        return decorator(cls)


# === Utility Functions ===

def get_agent_config(cls: Type) -> Optional[Dict[str, Any]]:
    """Get the agent configuration from a decorated class."""
    return getattr(cls, '_agent_config', None)


def is_agent_class(cls: Type) -> bool:
    """Check if a class is decorated with @agent."""
    return hasattr(cls, '_agent_config')


def get_agent_name(cls: Type) -> Optional[str]:
    """Get the agent name from a decorated class."""
    config = get_agent_config(cls)
    return config.get('name') if config else None 