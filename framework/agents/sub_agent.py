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

import uuid
from collections.abc import AsyncIterator
from functools import cached_property
from typing import Any, Optional

from pydantic import BaseModel, Field, create_model

from ..logging.enhanced_logger import get_logger
from ..models.enums import ExecutionType
from ..models.executable import Event, ExecutionContext
from ..utils.kwargs_utils import build_call_id
from .agent import Agent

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

    def __init__(
        self,
        name: str | None = None,
        description: str | None = None,
        icon: str | None = None,
        master_agent_name: str | None = None,
        **config_overrides,
    ):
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
            name=name, description=description, icon=icon, **config_overrides
        )

        # Generate unique ID for this sub-agent
        self._id = str(uuid.uuid4())

        # Sub-agent specific attributes
        self.master_agent_name = master_agent_name

        # Store registration metadata
        self._registration_metadata: dict[str, Any] | None = None

        # Auto-configure as tool if not decorated
        if not hasattr(self.__class__, "_agent_config"):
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
            "auto_configured": True,
        }

        logger.debug(f"Auto-configured SubAgent '{self.name}' as tool")

    @property
    def id(self) -> str:
        """Get the unique identifier for this sub-agent."""
        return self._id

    @property
    def role(self) -> ExecutionType:
        """Sub-agents have SUB_AGENT role."""
        return ExecutionType.SUB_AGENT

    @cached_property
    def tool_schema(self) -> type[BaseModel]:
        """Generate Pydantic schema for tool calling."""
        return self._create_tool_schema()

    def _create_tool_schema(self) -> type[BaseModel]:
        """
        Create tool schema for this sub-agent.

        This schema allows master agents to call this sub-agent as a tool.
        Uses direct field definition for clean, maintainable code.
        """
        schema_model_name = f"{self.name.replace(' ', '_')}ToolInputModel"

        # Use a concise, consistent description without config-based overrides
        final_context_description = (
            "Relevant background or situational awareness from the broader "
            "user conversation that could help this specialized agent perform its task "
            "more effectively. This agent has no memory of prior turns beyond what's "
            "provided here and in the message."
        )

        try:
            # Define fields directly - clean, maintainable approach
            fields = {
                "message": (
                    str,
                    Field(
                        ...,
                        description="The specific task, request, or question to delegate "
                        "to this specialized agent.",
                    ),
                ),
                "additional_context": (
                    str,
                    Field(default="", description=final_context_description),
                ),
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
                        description="Override the default LLM model for this sub-agent call. Valid values: gpt-4o, gpt-4o-mini, o3, o4-mini, gpt-4.1, gpt-4.1-mini, gpt-4.1-nano, gpt-4.5-preview",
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
                        description="Enable a pre-execution planning phase for complex tasks. The agent will formulate a step-by-step plan before acting. Set to True to enable, False to disable.",
                    ),
                ),
                "enable_reasoning": (
                    Optional[bool],
                    Field(
                        default=None,
                        description="Enable a post-tool execution thinking phase. The agent will analyze tool results and reflect on its progress before deciding on the next action. Set to True to enable, False to disable.",
                    ),
                ),
                "enable_reflection": (
                    Optional[bool],
                    Field(
                        default=None,
                        description="Enable a post-response self-critique phase. The agent will evaluate its own answer for quality and accuracy, and attempt to refine it if necessary. Set to True to enable, False to disable.",
                    ),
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

            # Create the model directly - no mock functions needed
            schema_model = create_model(schema_model_name, **fields)

            logger.debug(
                f"Generated clean schema for sub-agent '{self.name}' using direct field definition"
            )

            return schema_model

        except Exception as e:
            logger.error(
                f"Failed to create tool schema for sub-agent '{self.name}': {e}"
            )
            # Return a minimal schema as fallback
            return create_model(
                f"{self.name.replace(' ', '_')}ToolInputModel",
                message=(
                    str,
                    Field(..., description="The message to send to this sub-agent"),
                ),
                additional_context=(
                    str,
                    Field(default="", description="Additional context"),
                ),
            )

    def get_tool_definition(self) -> dict[str, Any]:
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
                "required": required,
            }

            return {
                "type": "function",
                "function": {
                    "name": self.name,
                    "description": self.description or f"Sub-agent: {self.name}",
                    "parameters": parameters,
                },
            }
        except Exception as e:
            logger.error(
                f"Failed to generate tool definition for sub-agent '{self.name}': {e}"
            )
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
                                "description": "The message to send to this sub-agent",
                            }
                        },
                        "required": ["message"],
                    },
                },
            }

    async def execute_as_tool(
        self,
        message: str,
        additional_context: str = "",
        conversation_id: str | None = None,
        model: str | None = None,
        temperature: float | None = None,
        enable_retrieval: bool | None = None,
        enable_planning: bool | None = None,
        enable_reasoning: bool | None = None,
        enable_reflection: bool | None = None,
        parent_call_id: str | None = None,
        message_id: str | None = None,
        conversation_history: list[dict[str, Any]] | None = None,
        reset_conversation_history: bool | None = None,
        **kwargs,
    ) -> AsyncIterator[Event]:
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
        call_id = build_call_id("sub_agent")

        # Prepare the message for the sub-agent
        request = message
        if additional_context.strip():
            request = f"{message}\n\n{additional_context}"

        # Run sub-agent with conversation history - store operations handled in _do()
        async for event in self.run(
            input=request,
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=kwargs.get("root_call_id", call_id),
            stream=True,
            verbose=kwargs.get("verbose", False),
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=conversation_history,
            # Pass capability overrides directly to run() method
            enable_retrieval=enable_retrieval,
            enable_planning=enable_planning,
            enable_reasoning=enable_reasoning,
            enable_reflection=enable_reflection,
            # Pass LLM overrides as well
            model_override=model,
            temperature_override=temperature,
            # Pass reset flag to _do method
            reset_conversation_history=reset_conversation_history,
        ):
            yield event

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
            "tool_definition": self.get_tool_definition(),
        }

        logger.debug(
            f"Registered sub-agent '{self.name}' with master agent '{master_agent_name}'"
        )

    def get_registration_metadata(self) -> dict[str, Any] | None:
        """Get the registration metadata for this sub-agent."""
        return self._registration_metadata

    async def _do(
        self, input: str, context: ExecutionContext, **kwargs
    ) -> AsyncIterator[Event]:
        """
        Override Agent's _do method to handle JSON input arguments and conversation store management.

        Sub-agents can receive either:
        1. JSON string (when called as tools) - parse to extract message and context
        2. Plain string (when called directly) - use as message directly

        This method also handles loading/storing conversation history from the ConversationStore
        for persistent memory across sub-agent calls within the same conversation.

        Args:
            input: Either JSON string with tool arguments or plain message string
            context: Execution context
            **kwargs: Additional arguments passed to parent _do method

        Yields:
            Events from sub-agent execution
        """
        # Handle conversation store operations (load history, apply memory management)
        reset_requested = kwargs.pop("reset_conversation_history", None)

        try:
            from ..services import ServiceRegistry
            from ..services.conversation_store import (
                ConversationStore,
                build_thread_key,
            )

            thread_key = build_thread_key(context.conversation_id, self.identifier)
            if thread_key:
                # Ensure a ConversationStore is available; auto-provision in-memory store if missing
                try:
                    store: ConversationStore = ServiceRegistry.get(
                        "conversation_store", ConversationStore
                    )
                except Exception:
                    # Lazy register an in-memory store to guarantee sub-agent memory works without full startup
                    try:
                        from ..services.in_memory_conversation_store import (
                            InMemoryConversationStore,
                        )

                        ServiceRegistry.register(
                            "conversation_store", InMemoryConversationStore()
                        )
                        store = ServiceRegistry.get(
                            "conversation_store", ConversationStore
                        )
                    except Exception:
                        store = None  # Proceed without store if even fallback fails
                if reset_requested:
                    store.reset_thread(thread_key)
                prior_messages = store.load_messages(thread_key)
                if prior_messages:
                    context.conversation_history = prior_messages

                    # Apply memory management BEFORE execution (like main agent's _do start)
                    from .conversation_memory import (
                        ConversationMemoryManager,
                        MemoryConfig,
                    )

                    memory_config = MemoryConfig(
                        max_total_messages=self.config.max_conversation_messages,
                        target_messages=self.config.target_conversation_messages,
                        preserve_recent_turns=self.config.preserve_recent_turns,
                    )
                    memory_manager = ConversationMemoryManager(memory_config)
                    context.conversation_history = (
                        memory_manager.manage_conversation_history(
                            context.conversation_history
                        )
                    )
        except Exception:
            # If store not available, proceed with original history
            pass

        # Try to parse input as JSON (tool call format)
        message = input
        additional_context = ""

        if isinstance(input, str) and input.strip().startswith("{"):
            try:
                import json

                args = json.loads(input)
                if isinstance(args, dict):
                    # Extract message and additional context from JSON arguments
                    message = args.get("message", "")
                    additional_context = args.get("additional_context", "")

                    # Combine message and context for processing
                    if additional_context.strip():
                        message = f"{message}\n\n{additional_context}"
            except json.JSONDecodeError:
                # If JSON parsing fails, treat as plain string message
                pass

        # Call parent _do method with the processed message
        async for event in super()._do(message, context, **kwargs):
            yield event

        # After execution completes, save the updated conversation history to store
        try:
            from ..services import ServiceRegistry
            from ..services.conversation_store import (
                ConversationStore,
                build_thread_key,
            )

            thread_key = build_thread_key(context.conversation_id, self.identifier)
            if thread_key:
                # Ensure a ConversationStore is available; auto-provision in-memory store if missing
                try:
                    store: ConversationStore = ServiceRegistry.get(
                        "conversation_store", ConversationStore
                    )
                except Exception:
                    try:
                        from ..services.in_memory_conversation_store import (
                            InMemoryConversationStore,
                        )

                        ServiceRegistry.register(
                            "conversation_store", InMemoryConversationStore()
                        )
                        store = ServiceRegistry.get(
                            "conversation_store", ConversationStore
                        )
                    except Exception:
                        store = None
                # Store the complete updated conversation history (same as main agent approach)
                # The context.conversation_history has been updated by reference during execution
                store.store_messages(thread_key, context.conversation_history)

                # Apply memory management (implementation handles config internally)
                store.apply_memory_management(thread_key)
        except Exception:
            # Store failures must not impact execution
            pass

    def to_dict(self) -> dict[str, Any]:
        """
        Convert sub-agent to dictionary with metadata.

        Returns:
            Dictionary with sub-agent information including tool schema and master agent
        """
        base_dict = super().to_dict()

        # Get tool definition safely
        tool_definition = {}
        try:
            tool_definition = self.get_tool_definition()
        except Exception:
            tool_definition = {}

        # Get registration metadata safely
        registration_metadata = {}
        try:
            registration_metadata = self.get_registration_metadata() or {}
        except Exception:
            registration_metadata = {}

        return {
            **base_dict,
            "id": self.id,
            "master_agent_name": self.master_agent_name,
            "tool_definition": tool_definition,
            "registration_metadata": registration_metadata,
            "sub_agent_type": "sub_agent",
        }

    def __repr__(self) -> str:
        return f"SubAgent(name={self.name}, master_agent={self.master_agent_name})"
