"""
Sub-Agent Framework

This module provides a SubAgent class that inherits from Agent with sub-agent-specific
functionality for being called as tools by master agents.

Key Features:
1. **Tool Integration**: Sub-agents can be called like tools by master agents
2. **Context Inheritance**: Inherits execution context from parent agent
3. **Schema Generation**: Automatic schema generation for tool calling
4. **Streaming Support**: Full streaming support with proper event handling
5. **Parameter Validation**: Validates input parameters for tool calls

- Sub-agents are full agents that can be called as tools
- They maintain their own state and can have predefined workflows
- They inherit context from the calling master agent
- All execution follows the Executable protocol with proper event streaming
"""

import json
import uuid
from typing import Any, Dict, List, Optional, AsyncIterator, Type, Tuple, Literal
from functools import cached_property

from pydantic import BaseModel, Field, create_model

from .agent import Agent
from ..models.executable import Event, EventType, ExecutionContext, EventMetadata
from ..models.enums import ExecutionType, MessageRole
from ..models.agent_models import AgentConfig
from ..streaming.enhanced_logger import get_logger

logger = get_logger()


class SubAgent(Agent):
    """
    Sub-Agent class that provides sub-agent capabilities.
    
    Sub-agents are full agents that can be called as tools by master agents.
    They provide:
    - Tool-like interface for master agents
    - Context inheritance from parent agent
    - Automatic schema generation
    - Full streaming support
    
    All execution follows the Executable protocol with proper event streaming.
    """
    
    # Default icon for all sub-agents
    _default_icon = "users"
    
    def __init__(self, 
                 name: Optional[str] = None, 
                 description: Optional[str] = None,
                 icon: Optional[str] = None,
                 master_agent_name: Optional[str] = None,
                 **config_overrides):
        """
        Initialize the SubAgent.
        
        Args:
            name: Sub-agent name (uses class name if not provided)
            description: Sub-agent description  
            icon: Optional icon for UI
            master_agent_name: Name of the master agent that can call this sub-agent
            **config_overrides: Additional configuration overrides
        """
        # Let Agent handle basic initialization
        super().__init__(
            name=name, 
            description=description, 
            icon=icon,
            **config_overrides
        )
        
        # Sub-agent specific attributes
        self.master_agent_name = master_agent_name
        
        # Store registration metadata
        self._registration_metadata: Optional[Dict[str, Any]] = None
        
        # Auto-configure as tool if not decorated
        if not hasattr(self.__class__, '_agent_config'):
            self._auto_configure_as_tool()
    
    def _auto_configure_as_tool(self) -> None:
        """
        Auto-configure undecorated SubAgent instances as tools.
        
        This ensures that even undecorated SubAgent instances have all the
        necessary tool capabilities for being called by master agents.
        """
        # Create minimal agent config for undecorated instances
        self._agent_config = {
            "name": self.name,
            "description": self.description or f"Sub-agent: {self.name}",
            "agent_type": "sub_agent",
            "auto_configured": True
        }
        
        logger.debug(f"Auto-configured SubAgent '{self.name}' as tool")
    
    @property
    def role(self) -> ExecutionType:
        """Sub-agents have SUB_AGENT role."""
        return ExecutionType.SUB_AGENT
    
    @cached_property
    def tool_schema(self) -> Type[BaseModel]:
        """Generate Pydantic schema for tool calling."""
        return self._create_tool_schema()
    
    def _create_tool_schema(self) -> Type[BaseModel]:
        """
        Create enhanced tool schema for this sub-agent.
        
        This schema allows master agents to call this sub-agent as a tool.
        Uses enhanced schema generation for better LLM guidance.
        """
        schema_model_name = f"{self.name.replace(' ', '_')}ToolInputModel"
        
        # Use enhanced schema generation for sub-agent context description
        # Check various config sources for custom context description
        custom_context_desc = None
        if hasattr(self.config, 'custom_instructions') and self.config.custom_instructions:
            custom_context_desc = self.config.custom_instructions
        elif hasattr(self.config, 'additional_context') and self.config.additional_context:
            if isinstance(self.config.additional_context, dict):
                custom_context_desc = self.config.additional_context.get('context_description')
            elif isinstance(self.config.additional_context, str):
                custom_context_desc = self.config.additional_context
        
        default_context_desc = (
            "REQUIRED. Relevant background or situational awareness from the broader "
            "user conversation that could help this specialized agent perform its task "
            "more effectively. This agent has no memory of prior turns beyond what's "
            "provided here and in the message. If no additional context is needed, "
            "provide an empty string (\"\"). Consider including: conversation history, "
            "user preferences, previous results, or any other relevant background."
        )
        final_context_description = custom_context_desc or default_context_desc

        try:
            # Define fields for the sub-agent tool input model
            fields = {
                "message": (
                    str,
                    Field(
                        ...,
                        description="The specific task, request, or question to delegate "
                                   "to this specialized agent."
                    )
                ),
                "additional_context": (
                    str,
                    Field(
                        ...,
                        description=final_context_description
                    )
                ),
                "conversation_id": (
                    Optional[str],
                    Field(default=None, description="The ID of the current conversation, if available.")
                ),
                # === Overrides for Sub-Agent Execution ===
                "model": (
                    Optional[str],
                    Field(
                        default=None,
                        description="Override the default LLM model for this sub-agent call. Valid values: gpt-4o, gpt-4o-mini, o3, o4-mini, gpt-4.1, gpt-4.1-mini, gpt-4.1-nano, gpt-4.5-preview"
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
                        description="Enable a pre-execution planning phase for complex tasks. The agent will formulate a step-by-step plan before acting. Set to True to enable, False to disable."
                    )
                ),
                "enable_reasoning": (
                    Optional[bool],
                    Field(
                        default=None,
                        description="Enable a post-tool execution thinking phase. The agent will analyze tool results and reflect on its progress before deciding on the next action. Set to True to enable, False to disable."
                    )
                ),
                "enable_reflection": (
                    Optional[bool],
                    Field(
                        default=None,
                        description="Enable a post-response self-critique phase. The agent will evaluate its own answer for quality and accuracy, and attempt to refine it if necessary. Set to True to enable, False to disable."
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
            
            # Create the model using enhanced schema generation approach
            schema_model = create_model(schema_model_name, **fields)
            
            # Enhance the schema with additional metadata if possible
            try:
                from ..utils.schema_utils import create_enhanced_openai_schema
                
                # Create a mock function signature to generate enhanced OpenAI schema
                def mock_sub_agent_function(
                    message: str,
                    additional_context: str,
                    conversation_id: Optional[str] = None,
                    model: Optional[str] = None,
                    temperature: Optional[float] = None,
                    enable_planning: Optional[bool] = None,
                    enable_reasoning: Optional[bool] = None,
                    enable_reflection: Optional[bool] = None,
                    enable_retrieval: Optional[bool] = None
                ):
                    """Mock function for enhanced schema generation"""
                    pass
                
                # Generate enhanced schema with descriptions
                param_descriptions = {
                    "message": "The specific task, request, or question to delegate to this specialized agent",
                    "additional_context": final_context_description,
                    "conversation_id": "The ID of the current conversation, if available",
                    "model": "Override the default LLM model for this sub-agent call",
                    "temperature": "Override the default temperature (0.0 to 2.0)",
                    "enable_planning": "Enable pre-execution planning phase",
                    "enable_reasoning": "Enable post-tool execution thinking phase", 
                    "enable_reflection": "Enable post-response self-critique phase",
                    "enable_retrieval": "Enable retrieval (knowledge base auto-search) phase"
                }
                
                enhanced_schema = create_enhanced_openai_schema(
                    mock_sub_agent_function,
                    self.name,
                    param_descriptions
                )
                
                # Store enhanced schema on the model
                schema_model.__enhanced_openai_schema__ = enhanced_schema  # type: ignore
                
                logger.debug(f"Generated enhanced schema for sub-agent '{self.name}' with rich type information")
                
            except Exception as schema_enhancement_error:
                logger.debug(f"Enhanced schema generation failed for sub-agent '{self.name}', using standard schema: {schema_enhancement_error}")
            
            return schema_model
            
        except Exception as e:
            logger.error(f"Failed to create tool schema for sub-agent '{self.name}': {e}")
            # Return a minimal schema as fallback
            return create_model(
                f"{self.name.replace(' ', '_')}ToolInputModel",
                message=(str, Field(..., description="The message to send to this sub-agent")),
                additional_context=(str, Field(default="", description="Additional context"))
            )
    
    def get_tool_definition(self) -> Dict[str, Any]:
        """
        Return the tool definition in OpenAI function calling format.
        
        This allows sub-agents to be called like tools by master agents.
        """
        try:
            # Convert Pydantic schema to OpenAI format
            schema_dict = self.tool_schema.model_json_schema()
            # Clean up the schema for OpenAI
            properties = schema_dict.get("properties", {})
            required = schema_dict.get("required", [])
            
            # Remove Pydantic-specific fields
            for prop_name, prop_def in properties.items():
                prop_def.pop("title", None)
            
            parameters = {
                "type": "object",
                "properties": properties,
                "required": required
            }
            
            return {
                "type": "function",
                "function": {
                    "name": self.name,
                    "description": self.description or f"Sub-agent: {self.name}",
                    "parameters": parameters
                }
            }
        except Exception as e:
            logger.error(f"Failed to generate tool definition for sub-agent '{self.name}': {e}")
            return {
                "type": "function",
                "function": {
                    "name": self.name,
                    "description": self.description or f"Sub-agent: {self.name}",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "message": {
                                "type": "string",
                                "description": "The message to send to this sub-agent"
                            }
                        },
                        "required": ["message"]
                    }
                }
            }
    
    async def execute_as_tool(self, 
                             message: str,
                             additional_context: str = "",
                             conversation_id: Optional[str] = None,
                             model: Optional[str] = None,
                             temperature: Optional[float] = None,
                             enable_retrieval: Optional[bool] = None,
                             enable_planning: Optional[bool] = None,
                             enable_reasoning: Optional[bool] = None,
                             enable_reflection: Optional[bool] = None,
                             parent_call_id: Optional[str] = None,
                             message_id: Optional[str] = None,
                             conversation_history: Optional[List[Dict[str, Any]]] = None,
                             **kwargs) -> AsyncIterator[Event]:
        """
        Execute the sub-agent as a tool and yield events.
        
        This method allows the sub-agent to be called like a tool by master agents.
        
        Args:
            message: The message to send to the sub-agent
            additional_context: Additional context for the sub-agent
            conversation_id: Conversation ID (inherited from parent)
            model: Override LLM model
            temperature: Override LLM temperature
            enable_retrieval: Override retrieval setting
            enable_planning: Override planning setting
            enable_reasoning: Override reasoning setting
            enable_reflection: Override reflection setting
            parent_call_id: Parent call ID for context inheritance
            message_id: Message ID for context inheritance
            conversation_history: Optional conversation history from parent agent
            **kwargs: Additional arguments
            
        Yields:
            Events from sub-agent execution
        """
        # Create call ID for this sub-agent call
        call_id = f"sub_agent_{uuid.uuid4().hex[:8]}"
        
        # Prepare the message for the sub-agent
        request = message
        if additional_context.strip():
            request = f"{message}\n\n{additional_context}"
        
        # Temporarily override configuration if provided
        original_config = {}
        if model is not None:
            original_config['model'] = self.config.llm_config.get('model')
            self.config.llm_config['model'] = model
        if temperature is not None:
            original_config['temperature'] = self.config.llm_config.get('temperature')
            self.config.llm_config['temperature'] = temperature
        
        # Override capability settings if provided
        capability_overrides = {}
        if enable_retrieval is not None:
            capability_overrides['enable_retrieval'] = self.config.enable_retrieval
            self.config.enable_retrieval = enable_retrieval
        if enable_planning is not None:
            capability_overrides['enable_planning'] = self.config.enable_planning
            self.config.enable_planning = enable_planning
        if enable_reasoning is not None:
            capability_overrides['enable_reasoning'] = self.config.enable_reasoning
            self.config.enable_reasoning = enable_reasoning
        if enable_reflection is not None:
            capability_overrides['enable_reflection'] = self.config.enable_reflection
            self.config.enable_reflection = enable_reflection
        
        try:
            # Run sub-agent and yield all its events
            async for event in self.run(
                input=request,
                call_id=call_id,
                parent_call_id=parent_call_id,
                root_call_id=kwargs.get('root_call_id', call_id),
                stream=True,
                verbose=kwargs.get('verbose', False),
                conversation_id=conversation_id,
                message_id=message_id,
                conversation_history=conversation_history
            ):
                yield event
        finally:
            # Restore original configuration
            if 'model' in original_config:
                self.config.llm_config['model'] = original_config['model']
            if 'temperature' in original_config:
                self.config.llm_config['temperature'] = original_config['temperature']
            
            # Restore capability settings
            for capability, original_value in capability_overrides.items():
                setattr(self.config, capability, original_value)
    
    def register_with_master_agent(self, master_agent_name: str) -> None:
        """
        Register this sub-agent with a master agent.
        
        Args:
            master_agent_name: Name of the master agent to register with
        """
        self.master_agent_name = master_agent_name
        
        # Store registration metadata
        self._registration_metadata = {
            "registration_type": "sub_agent",
            "sub_agent_class": self.__class__,
            "target_master_agent_name": master_agent_name,
            "agent_config": self.config.model_dump(),
            "schema_class": self.tool_schema,
            "tool_definition": self.get_tool_definition()
        }
        
        logger.debug(f"Registered sub-agent '{self.name}' with master agent '{master_agent_name}'")
    
    def get_registration_metadata(self) -> Optional[Dict[str, Any]]:
        """Get the registration metadata for this sub-agent."""
        return self._registration_metadata
    
    def __repr__(self) -> str:
        return f"SubAgent(name={self.name}, master_agent={self.master_agent_name})" 