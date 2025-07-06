"""
Sub-Agent Decorator

A clean, simple decorator for registering agent classes as tools that can be
called by master agents, enabling hierarchical agent structures.

Usage:
    @agent(name="ResearchAgent")
    class ResearchAgent(BaseAgent):
        pass
    
    @register_agent(master_agent="MasterAgent")
    class ResearchAgent(BaseAgent):
        pass
"""

from typing import Any, Dict, List, Optional, Type, Callable, Tuple, AsyncGenerator, get_type_hints
from collections.abc import Awaitable
import uuid
import asyncio

from pydantic import BaseModel, Field, create_model

from ..streaming.enhanced_logger import get_logger
from ..models.stream_models import MessageChunk, ExecutionContext
from ..models.enums import ChunkStage, ChunkState, ExecutionType
from ..models.core_models import ToolRequest

logger = get_logger()


# === Exceptions ===

class InvalidAgentDefinitionError(Exception):
    """Exception raised for invalid agent definitions."""
    
    def __init__(self, agent_name: str, message: str):
        super().__init__(f"Invalid agent definition for '{agent_name}': {message}")
        self.agent_name = agent_name


# === Schema Generation ===

def create_sub_agent_schema(
    sub_agent_name: str,
    sub_agent_config: Dict[str, Any]
) -> Type[BaseModel]:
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
        "provide an empty string (\"\"). Consider including: conversation history, "
        "user preferences, previous results, or any other relevant background."
    )
    context_description = custom_context_desc or default_context_desc
    
    # Create valid model name
    schema_model_name = f"{sub_agent_name.replace(' ', '_')}ToolInputModel"
    
    # Define schema fields
    fields: Dict[str, Tuple[Type, Any]] = {
        "message": (
            str,
            Field(
                ...,
                description="The specific task, request, or question to delegate to this specialized agent."
            )
        ),
        "additional_context": (
            str,
            Field(
                ...,
                description=context_description
            )
        ),
        "conversation_id": (
            Optional[str],
            Field(default=None, description="The ID of the current conversation, if available.")
        ),
        "model": (
            Optional[str],
            Field(
                default=None,
                description="Override the default LLM model for this sub-agent call."
            )
        ),
        "temperature": (
            Optional[float],
            Field(
                default=None,
                ge=0.0,
                le=2.0,
                description="Override the default temperature for this sub-agent call (value between 0.0 and 2.0)."
            )
        ),
        "enable_planning": (
            Optional[bool],
            Field(
                default=None,
                description="Enable a pre-execution planning phase for complex tasks."
            )
        ),
        "enable_reasoning": (
            Optional[bool],
            Field(
                default=None,
                description="Enable a post-tool execution thinking phase."
            )
        ),
        "enable_reflection": (
            Optional[bool],
            Field(
                default=None,
                description="Enable a post-response self-critique phase."
            )
        ),
        "enable_retrieval": (
            Optional[bool],
            Field(
                default=None,
                description="Enable retrieval (knowledge base auto-search) phase."
            )
        )
    }
    
    try:
        return create_model(schema_model_name, **fields)
    except Exception as e:
        raise InvalidAgentDefinitionError(
            sub_agent_name,
            f"Failed to create tool schema for sub-agent: {str(e)}"
        ) from e


def create_sub_agent_wrapper(sub_agent_class: Type, master_agent_name: str) -> Callable:
    """
    Create a wrapper function that handles sub-agent execution.
    
    This wrapper function will be called when the sub-agent is invoked as a tool.
    """
    sub_agent_config = getattr(sub_agent_class, '_agent_config', {})
    sub_agent_name = sub_agent_config.get('name', sub_agent_class.__name__)
    
    async def sub_agent_tool_wrapper(
        message: str,
        additional_context: str,
        conversation_id: Optional[str] = None,
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        enable_retrieval: Optional[bool] = None,
        enable_planning: Optional[bool] = None,
        enable_reasoning: Optional[bool] = None,
        enable_reflection: Optional[bool] = None,
        parent_call_id: Optional[str] = None,
        message_id: Optional[str] = None,
        **kwargs
    ) -> AsyncGenerator[MessageChunk, None]:
        """
        Execute the sub-agent and yield results as message chunks.
        
        This wrapper creates an instance of the sub-agent class and runs it
        with the provided parameters, yielding all response chunks.
        """
        logger.info(f"Invoking sub-agent '{sub_agent_name}' for master agent '{master_agent_name}'")
        
        # Create execution context for this sub-agent call
        call_id = f"sub_agent_{uuid.uuid4().hex[:8]}"
        execution_context = ExecutionContext.create(
            conversation_id=conversation_id or "temp",
            message_id=message_id or "temp",
            call_type=ExecutionType.SUB_AGENT,
            call_name=sub_agent_name,
            call_id=call_id,
            root_call_id=kwargs.get('root_call_id', call_id),
            parent_call_id=parent_call_id
        )
        
        # Emit input chunk to show what was passed to sub-agent
        input_content = ToolRequest(
            name=sub_agent_name,
            arguments={
                "message": message,
                "additional_context": additional_context,
                "model": model,
                "temperature": temperature,
                "enable_retrieval": enable_retrieval,
                "enable_planning": enable_planning,
                "enable_reasoning": enable_reasoning,
                "enable_reflection": enable_reflection,
            },
            call_id=execution_context.call_id,
            parent_call_id=execution_context.parent_call_id,
            conversation_id=execution_context.conversation_id
        )
        
        input_chunk = MessageChunk.from_context(
            context=execution_context,
            stage=ChunkStage.INPUT,
            state=ChunkState.ACTIVE,
            content=input_content.model_dump(),
            display_config={
                "type": "json",
                "title": f"{sub_agent_name} Request",
                "icon": "document_text",
                "expandable": True,
                "start_expanded": False,
                "show_header": True
            }
        )
        yield input_chunk
        
        try:
            # Create sub-agent instance (this should use dependency injection in production)
            sub_agent_instance = sub_agent_class()
            
            # Prepare the message for the sub-agent
            request = message
            if additional_context.strip():
                request = f"{message}\n\n{additional_context}"
            
            # Run sub-agent and yield all its chunks
            response = sub_agent_instance.run(
                message=request,
                conversation_id=conversation_id,
                message_id=message_id,
                history=[],
                parent_call_id=execution_context.parent_call_id,
                call_id=execution_context.call_id,
                model_override=model,
                temperature_override=temperature,
                enable_retrieval_override=enable_retrieval,
                enable_planning_override=enable_planning,
                enable_reasoning_override=enable_reasoning,
                enable_reflection_override=enable_reflection
            )
            
            # Stream all chunks from the sub-agent
            async for chunk in response:
                yield chunk
                
        except Exception as e:
            logger.error(f"Sub-agent '{sub_agent_name}' raised exception: {e}")
            # TODO: Emit error chunk here
            raise
    
    return sub_agent_tool_wrapper


# === Main Decorator ===

def register_agent(master_agent: str) -> Callable:
    """
    Decorator to register an agent class as a sub-agent tool.
    
    This decorator marks an @agent-decorated class as a sub-agent that can be
    called as a tool by the specified master agent. It creates the necessary
    schema and wrapper functions for the sub-agent to function as a tool.
    
    Args:
        master_agent: Name of the master agent that will use this sub-agent as a tool
    
    Returns:
        The decorated class with sub-agent tool metadata
    
    Raises:
        InvalidAgentDefinitionError: If the class is not properly configured
    
    Examples:
        >>> @agent(name="ResearchAgent", description="Research specialist")
        ... class ResearchAgent(BaseAgent):
        ...     pass
        ...
        >>> @register_agent(master_agent="MasterAgent")
        ... class ResearchAgent(BaseAgent):
        ...     pass
        
        >>> # The ResearchAgent can now be called as a tool by MasterAgent
    """
    
    def decorator(cls: Type) -> Type:
        # Import here to avoid circular imports
        from ..agents.base_agent import BaseAgent
        
        # Validate that the class is decorated with @agent
        if not hasattr(cls, "_agent_config"):
            raise InvalidAgentDefinitionError(
                cls.__name__,
                "Class must be decorated with @agent before @register_agent."
            )
        
        # Validate that the class inherits from BaseAgent
        if not issubclass(cls, BaseAgent):
            raise InvalidAgentDefinitionError(
                cls.__name__,
                "Class must inherit from BaseAgent to be registered as a sub-agent tool."
            )
        
        # Get agent configuration
        sub_agent_config = cls._agent_config
        sub_agent_name = sub_agent_config.get("name", cls.__name__)
        
        try:
            # Create schema and wrapper for the sub-agent tool
            schema_class = create_sub_agent_schema(sub_agent_name, sub_agent_config)
            wrapper_func = create_sub_agent_wrapper(cls, master_agent)
            
            # Store sub-agent tool metadata on the class
            cls._sub_agent_tool_schema = schema_class
            cls._sub_agent_tool_wrapper = wrapper_func
            cls._sub_agent_master_agent = master_agent
            
            # Store registration information
            cls._sub_agent_registration = {
                "registration_type": "sub_agent",
                "sub_agent_class": cls,
                "target_master_agent_name": master_agent,
                "agent_config": sub_agent_config,
                "schema_class": schema_class,
                "wrapper_func": wrapper_func
            }
            
            logger.debug(f"Registered sub-agent '{sub_agent_name}' for master agent '{master_agent}'")
            
        except Exception as e:
            logger.error(f"Failed to register sub-agent '{sub_agent_name}': {e}")
            raise InvalidAgentDefinitionError(
                sub_agent_name,
                f"Registration failed: {str(e)}"
            ) from e
        
        return cls
    
    return decorator


# === Utility Functions ===

def get_sub_agent_registration(cls: Type) -> Optional[Dict[str, Any]]:
    """Get the sub-agent registration information from a decorated class."""
    return getattr(cls, '_sub_agent_registration', None)


def is_sub_agent_class(cls: Type) -> bool:
    """Check if a class is registered as a sub-agent."""
    return hasattr(cls, '_sub_agent_registration')


def get_sub_agent_schema(cls: Type) -> Optional[Type[BaseModel]]:
    """Get the Pydantic schema for a sub-agent tool."""
    return getattr(cls, '_sub_agent_tool_schema', None)


def get_sub_agent_wrapper(cls: Type) -> Optional[Callable]:
    """Get the wrapper function for a sub-agent tool."""
    return getattr(cls, '_sub_agent_tool_wrapper', None) 