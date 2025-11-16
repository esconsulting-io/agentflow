"""
Sub-agent decorator for configuring SubAgent classes with tool capabilities.
@sub_agent(name="ResearchAgent", master_agents=["MasterAgent"], ...)
"""
import inspect
import uuid
from collections.abc import AsyncGenerator, Callable
from typing import Any, Optional

from pydantic import BaseModel, Field, create_model

from framework.decorators.exceptions import InvalidAgentDefinitionError
from framework.logging.enhanced_logger import get_logger
from framework.models.executable import ExecutionContext

logger = get_logger()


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
        from framework.agents.sub_agent import SubAgent

        agent_name = name or cls.__name__
        agent_description = description
        if agent_description is None:
            docstring = inspect.getdoc(cls)
            agent_description = docstring.split("\n")[0].strip() if docstring else f"Sub-agent: {agent_name}"

        if not issubclass(cls, SubAgent):
            raise InvalidAgentDefinitionError(agent_name, f"Class '{cls.__name__}' must inherit from SubAgent")

        master_agents_list = (
            [master_agents] if isinstance(master_agents, str) else
            master_agents if isinstance(master_agents, list) else
            []
        ) if master_agents else []

        approval_config = _process_sub_agent_approval_config(require_approval, agent_name)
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

        if llm_config is not None:
            config["llm_config"] = llm_config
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

        cls._agent_config = config

        if master_agents_list:
            cls._sub_agent_registration = {
                "registration_type": "sub_agent",
                "sub_agent_class": cls,
                "target_master_agent_names": master_agents_list,
                "agent_config": config,
                "is_sub_agent_class": True,
                "auto_register": True,
            }
            from framework.registry import register_sub_agent_for_auto_registration
            register_sub_agent_for_auto_registration(cls, master_agents_list, config)

        return cls

    if cls is None:
        return decorator
    else:
        return decorator(cls)


def create_sub_agent_schema(sub_agent_name: str, sub_agent_config: dict[str, Any]) -> type[BaseModel]:
    """Create Pydantic schema for sub-agent tool parameters."""
    context_description = sub_agent_config.get("sub_agent_tool_context_description") or (
        "REQUIRED. Relevant background or situational awareness from the broader "
        "user conversation that could help this specialized agent perform its task "
        "more effectively. This agent has no memory of prior turns beyond what's "
        "provided here and in the message. If no additional context is needed, "
        'provide an empty string (""). Consider including: conversation history, '
        "user preferences, previous results, or any other relevant background."
    )
    schema_model_name = f"{sub_agent_name.replace(' ', '_')}ToolInputModel"
    fields = {
        "message": (
            str,
            Field(
                ...,
                description="The specific task, request, or question to delegate to this specialized agent.",
            ),
        ),
        "additional_context": (str, Field(..., description=context_description)),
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
    return create_model(schema_model_name, **fields)


def create_sub_agent_wrapper(sub_agent_class: type, master_agent_name: str) -> Callable:
    """Create wrapper function for sub-agent execution."""
    sub_agent_config = getattr(sub_agent_class, "_agent_config", {})
    sub_agent_name = sub_agent_config.get("name", sub_agent_class.__name__)

    async def sub_agent_tool_wrapper(message: str, additional_context: str, conversation_id: str | None = None,
                                     model: str | None = None, temperature: float | None = None,
                                     enable_retrieval: bool | None = None, enable_planning: bool | None = None,
                                     enable_reasoning: bool | None = None, enable_reflection: bool | None = None,
                                     parent_call_id: str | None = None, message_id: str | None = None,
                                     reset_conversation_history: bool | None = None, **kwargs) -> AsyncGenerator[Any, None]:
        """Execute the sub-agent and yield events."""
        sub_agent_instance = sub_agent_class()
        async for event in sub_agent_instance.execute_as_tool(
            message=message,
            additional_context=additional_context,
            conversation_id=conversation_id,
            model=model,
            temperature=temperature,
            enable_retrieval=enable_retrieval,
            enable_planning=enable_planning,
            enable_reasoning=enable_reasoning,
            enable_reflection=enable_reflection,
            parent_call_id=parent_call_id,
            message_id=message_id,
            reset_conversation_history=reset_conversation_history,
            **kwargs,
        ):
            yield event

    return sub_agent_tool_wrapper


def register_agent(master_agent: str) -> Callable:
    """Decorator to manually register an agent class as a sub-agent tool."""
    def decorator(cls: type) -> type:
        from framework.agents.sub_agent import SubAgent
        if not hasattr(cls, "_agent_config"):
            raise InvalidAgentDefinitionError(cls.__name__, "Class must be decorated with @sub_agent before @register_agent.")
        if not issubclass(cls, SubAgent):
            raise InvalidAgentDefinitionError(cls.__name__, "Class must inherit from SubAgent.")
        
        cls._sub_agent_registration = {
            "registration_type": "sub_agent",
            "sub_agent_class": cls,
            "target_master_agent_name": master_agent,
            "agent_config": cls._agent_config,
            "is_sub_agent_class": True,
        }
        return cls
    return decorator


def get_sub_agent_config(cls: type) -> dict[str, Any] | None:
    """Get the sub-agent configuration from a decorated class."""
    return getattr(cls, "_agent_config", None)


def is_sub_agent_class(cls: type) -> bool:
    """Check if a class is decorated with @sub_agent."""
    config = getattr(cls, "_agent_config", {})
    return config.get("agent_type") == "sub_agent" if isinstance(config, dict) else False


def _process_sub_agent_approval_config(require_approval: bool, agent_name: str) -> Optional["ApprovalConfig"]:
    """Process approval configuration for sub-agent decorator."""
    if not require_approval:
        return None
    from framework.models.approval_models import ApprovalConfig
    return ApprovalConfig(enabled=True, timeout=300)
