"""
Sub-Agent Decorator

A decorator for enhancing SubAgent classes with tool capabilities and optional
auto-registration with master agents.

Usage:
    @sub_agent(name="ResearchAgent", master_agents=["MasterAgent"])
    class ResearchAgent(SubAgent):
        pass

    # For manual registration (if not using master_agents parameter)
    @register_agent(master_agent="MasterAgent")
    class ResearchAgent(SubAgent):
        pass
"""

import inspect
import uuid
from collections.abc import AsyncGenerator, Callable
from typing import Any, Optional

from pydantic import BaseModel, Field, create_model

from framework.logging.enhanced_logger import get_logger
from framework.models.executable import ExecutionContext

logger = get_logger()


# === Exceptions ===


class InvalidAgentDefinitionError(Exception):
    """Exception raised for invalid agent definitions."""

    def __init__(self, agent_name: str, message: str):
        super().__init__(f"Invalid agent definition for '{agent_name}': {message}")
        self.agent_name = agent_name


# === Main Sub-Agent Decorator ===


def sub_agent(
    cls: type | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    master_agents: str | list[str] | None = None,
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
    sub_agent_tool_context_description: str | None = None,
    enable_retrieval: bool = False,
    retrieval_config: dict[str, Any] | None = None,
    knowledge_bases: list[dict[str, Any]] | None = None,
    require_approval: bool = False,
) -> Callable:
    """
    Decorator to enhance a SubAgent class with tool capabilities.

    This decorator validates inheritance from SubAgent and stores configuration
    for later use during instantiation. It also sets up auto-registration
    if master_agents are specified.

    Args:
        cls: Class to decorate (when used without parentheses)
        name: Name of the sub-agent (defaults to class name)
        description: Description of the sub-agent's capabilities (defaults to docstring)
        master_agents: Master agent name(s) to auto-register with (string or list)
        system_prompt: System prompt for the sub-agent
        llm_config: Configuration for the LLM (model, temperature, etc.)
        reasoning_effort: Default reasoning effort for this sub-agent (minimal, low, medium, high)
        max_tokens: Maximum output tokens for this sub-agent
        top_p: Nucleus sampling parameter (0.0 to 1.0)
        frequency_penalty: Repetition penalty (-2.0 to 2.0)
        presence_penalty: Topic diversity penalty (-2.0 to 2.0)
        examples: List of example interactions showing how the sub-agent should behave
        icon: Optional UI icon identifier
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
        enable_reasoning: Enable thinking steps between tool calls
        reasoning_llm_config: LLM config for reasoning phase
        reasoning_prompt_template: Custom prompt for reasoning
        sub_agent_tool_context_description: Description for sub-agent tool context
        enable_retrieval: Enable retrieval (knowledge base auto-search)
        retrieval_config: Configuration for retrieval phase
        knowledge_bases: List of knowledge base configs for retrieval
        require_approval: Whether sub-agent requires human approval before execution.

    Returns:
        The decorated class with _agent_config attribute

    Raises:
        InvalidAgentDefinitionError: If the class doesn't inherit from SubAgent
    """

    def decorator(cls: type) -> type:
        # Import here to avoid circular imports
        from framework.agents.sub_agent import SubAgent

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
                agent_description = f"Sub-agent: {agent_name}"

        # Validate that the class inherits from SubAgent
        if not issubclass(cls, SubAgent):
            raise InvalidAgentDefinitionError(agent_name, f"Class '{cls.__name__}' must inherit from SubAgent")

        # Normalize master_agents to list
        master_agents_list = []
        if master_agents:
            if isinstance(master_agents, str):
                master_agents_list = [master_agents]
            elif isinstance(master_agents, list):
                master_agents_list = master_agents
            else:
                raise InvalidAgentDefinitionError(agent_name, "master_agents must be a string or list of strings")

        # Process approval configuration
        approval_config = _process_sub_agent_approval_config(require_approval, agent_name)

        # Store configuration on the class
        config = {
            "name": agent_name,
            "description": agent_description,
            "agent_type": "sub_agent",
            "master_agents": master_agents_list,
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
            "approval_config": approval_config,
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

        # Set up auto-registration if master_agents specified
        if master_agents_list:
            cls._sub_agent_registration = {  # type: ignore
                "registration_type": "sub_agent",
                "sub_agent_class": cls,
                "target_master_agent_names": master_agents_list,
                "agent_config": config,
                "is_sub_agent_class": True,
                "auto_register": True,
            }

            # Register for auto-registration
            from framework.registry import register_sub_agent_for_auto_registration

            register_sub_agent_for_auto_registration(cls, master_agents_list, config)

            logger.debug(
                f"Auto-registration configured for sub-agent '{agent_name}' with master agents: {master_agents_list}"
            )

        logger.debug(f"Enhanced SubAgent class '{cls.__name__}' with name '{agent_name}'")

        return cls

    # Handle both @sub_agent and @sub_agent() syntax
    if cls is None:
        # Called with parentheses: @sub_agent() or @sub_agent(name="...")
        return decorator
    else:
        # Called without parentheses: @sub_agent
        return decorator(cls)


# === Schema Generation ===


def create_sub_agent_schema(sub_agent_name: str, sub_agent_config: dict[str, Any]) -> type[BaseModel]:
    """
    Create a Pydantic schema for sub-agent tool parameters.

    This generates a schema that includes the standard sub-agent parameters
    plus any custom context description from the agent configuration.
    """
    # Get custom context description or use default
    custom_context_desc = sub_agent_config.get("sub_agent_tool_context_description")
    default_context_desc = (
        "REQUIRED. Relevant background or situational awareness from the broader "
        "user conversation that could help this specialized agent perform its task "
        "more effectively. This agent has no memory of prior turns beyond what's "
        "provided here and in the message. If no additional context is needed, "
        'provide an empty string (""). Consider including: conversation history, '
        "user preferences, previous results, or any other relevant background."
    )
    context_description = custom_context_desc or default_context_desc

    # Create valid model name
    schema_model_name = f"{sub_agent_name.replace(' ', '_')}ToolInputModel"

    # Define schema fields with proper typing
    fields = {
        "message": (
            str,
            Field(
                ...,
                description="The specific task, request, or question to delegate to this specialized agent.",
            ),
        ),
        "additional_context": (str, Field(..., description=context_description)),
        "conversation_id": (
            Optional[str],
            Field(
                default=None,
                description="The ID of the current conversation, if available.",
            ),
        ),
        "model": (
            Optional[str],
            Field(
                default=None,
                description="Override the default LLM model for this sub-agent call.",
            ),
        ),
        "temperature": (
            Optional[float],
            Field(
                default=None,
                ge=0.0,
                le=2.0,
                description="Override the default temperature for this sub-agent call (value between 0.0 and 2.0).",
            ),
        ),
        "enable_planning": (
            Optional[bool],
            Field(
                default=None,
                description="Enable a pre-execution planning phase for complex tasks.",
            ),
        ),
        "enable_reasoning": (
            Optional[bool],
            Field(default=None, description="Enable a post-tool execution thinking phase."),
        ),
        "enable_reflection": (
            Optional[bool],
            Field(default=None, description="Enable a post-response self-critique phase."),
        ),
        "enable_retrieval": (
            Optional[bool],
            Field(
                default=None,
                description="Enable retrieval (knowledge base auto-search) phase.",
            ),
        ),
        "reset_conversation_history": (
            Optional[bool],
            Field(
                default=None,
                description="If True, clears this sub-agent's conversation history for this conversation before running.",
            ),
        ),
    }

    try:
        return create_model(schema_model_name, **fields)
    except Exception as e:
        raise InvalidAgentDefinitionError(
            sub_agent_name, f"Failed to create tool schema for sub-agent: {str(e)}"
        ) from e


def create_sub_agent_wrapper(sub_agent_class: type, master_agent_name: str) -> Callable:
    """
    Create a wrapper function that handles sub-agent execution.

    This wrapper function will be called when the sub-agent is invoked as a tool.
    """
    sub_agent_config = getattr(sub_agent_class, "_agent_config", {})
    sub_agent_name = sub_agent_config.get("name", sub_agent_class.__name__)

    async def sub_agent_tool_wrapper(
        message: str,
        additional_context: str,
        conversation_id: str | None = None,
        model: str | None = None,
        temperature: float | None = None,
        enable_retrieval: bool | None = None,
        enable_planning: bool | None = None,
        enable_reasoning: bool | None = None,
        enable_reflection: bool | None = None,
        parent_call_id: str | None = None,
        message_id: str | None = None,
        reset_conversation_history: bool | None = None,
        **kwargs,
    ) -> AsyncGenerator[Any, None]:
        """
        Execute the sub-agent and yield results as events.

        This wrapper creates an instance of the sub-agent class and runs it
        with the provided parameters, yielding all response events.
        """
        logger.info(f"Invoking sub-agent '{sub_agent_name}' for master agent '{master_agent_name}'")

        # Create execution context for this sub-agent call
        call_id = f"sub_agent_{uuid.uuid4().hex[:8]}"
        ExecutionContext(
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=kwargs.get("root_call_id", call_id),
            stream=True,
            verbose=True,  # Default to True for consistency with tools
            conversation_id=conversation_id or "temp",
            message_id=message_id or "temp",
        )

        try:
            # Create sub-agent instance (this should use dependency injection in production)
            sub_agent_instance = sub_agent_class()

            # Use SubAgent's execute_as_tool method for proper parameter handling
            # NOTE: Capability overrides are ignored by sub-agents to maintain their configured behavior
            async for event in sub_agent_instance.execute_as_tool(
                message=message,
                additional_context=additional_context,
                conversation_id=conversation_id,
                model=model,
                temperature=temperature,
                # Capability parameters passed but will be ignored by execute_as_tool
                enable_retrieval=enable_retrieval,
                enable_planning=enable_planning,
                enable_reasoning=enable_reasoning,
                enable_reflection=enable_reflection,
                parent_call_id=parent_call_id,
                message_id=message_id,
                reset_conversation_history=reset_conversation_history,
                **kwargs,  # Fixed: Pass through kwargs which includes verbose
            ):
                yield event

        except Exception as e:
            logger.error(f"Sub-agent '{sub_agent_name}' raised exception: {e}")
            raise

    return sub_agent_tool_wrapper


# === Manual Registration Decorator ===


def register_agent(master_agent: str) -> Callable:
    """
    Decorator to manually register an agent class as a sub-agent tool.

    This is for cases where you don't want to use the master_agents parameter
    in the @sub_agent decorator, or for legacy compatibility.

    Args:
        master_agent: Name of the master agent that will use this sub-agent as a tool

    Returns:
        The decorated class with sub-agent tool metadata

    Raises:
        InvalidAgentDefinitionError: If the class is not properly configured

    Examples:
        >>> @sub_agent(name="ResearchAgent", description="Research specialist")
        ... class ResearchAgent(SubAgent):
        ...     pass
        ...
        >>> @register_agent(master_agent="MasterAgent")
        ... class ResearchAgent(SubAgent):
        ...     pass
    """

    def decorator(cls: type) -> type:
        # Import here to avoid circular imports
        from framework.agents.sub_agent import SubAgent

        # Type annotations to tell the type checker about dynamic attributes
        if hasattr(cls, "_agent_config"):
            sub_agent_config = cls._agent_config  # type: ignore
        else:
            raise InvalidAgentDefinitionError(
                cls.__name__,
                "Class must be decorated with @sub_agent before @register_agent.",
            )

        # Validate that the class inherits from SubAgent
        if not issubclass(cls, SubAgent):
            raise InvalidAgentDefinitionError(
                cls.__name__,
                "Class must inherit from SubAgent to be registered as a sub-agent tool.",
            )

        # Get agent configuration
        sub_agent_name = sub_agent_config.get("name", cls.__name__)

        try:
            # Store registration information for SubAgent classes
            cls._sub_agent_registration = {  # type: ignore
                "registration_type": "sub_agent",
                "sub_agent_class": cls,
                "target_master_agent_name": master_agent,
                "agent_config": sub_agent_config,
                "is_sub_agent_class": True,
            }

            logger.debug(f"Manually registered SubAgent '{sub_agent_name}' for master agent '{master_agent}'")

        except Exception as e:
            logger.error(f"Failed to register sub-agent '{sub_agent_name}': {e}")
            raise InvalidAgentDefinitionError(sub_agent_name, f"Registration failed: {str(e)}") from e

        return cls

    return decorator


# === Utility Functions ===


def get_sub_agent_config(cls: type) -> dict[str, Any] | None:
    """Get the sub-agent configuration from a decorated class."""
    return getattr(cls, "_agent_config", None)


def is_sub_agent_class(cls: type) -> bool:
    """Check if a class is decorated with @sub_agent."""
    return hasattr(cls, "_agent_config") and getattr(cls, "_agent_config", {}).get("agent_type") == "sub_agent"


def get_sub_agent_name(cls: type) -> str | None:
    """Get the sub-agent name from a decorated class."""
    config = get_sub_agent_config(cls)
    return config.get("name") if config else None


def get_sub_agent_registration(cls: type) -> dict[str, Any] | None:
    """Get the sub-agent registration information from a decorated class."""
    return getattr(cls, "_sub_agent_registration", None)


def get_sub_agent_schema(cls: type) -> type[BaseModel] | None:
    """Get the Pydantic schema for a sub-agent tool."""
    return getattr(cls, "_sub_agent_tool_schema", None)


def get_sub_agent_wrapper(cls: type) -> Callable | None:
    """Get the wrapper function for a sub-agent tool."""
    return getattr(cls, "_sub_agent_tool_wrapper", None)


def _process_sub_agent_approval_config(require_approval: bool, agent_name: str) -> Optional["ApprovalConfig"]:
    """
    Process approval configuration for sub-agent decorator.

    Args:
        require_approval: Boolean approval configuration
        agent_name: Name of the sub-agent for logging

    Returns:
        ApprovalConfig instance or None if no approval required
    """
    if not require_approval:
        return None

    # Import here to avoid circular imports
    from framework.models.approval_models import ApprovalConfig

    # Simple boolean configuration for sub-agents
    return ApprovalConfig(enabled=True, timeout=300)  # 5 minutes default
