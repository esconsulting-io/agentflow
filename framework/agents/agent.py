"""
Base Agent Framework

This module provides the foundational Agent class that all agents inherit from.
It provides core agent capabilities while following the Executable protocol.

Key Features:
1. **Tool Management**: Register and execute tools with proper event streaming
2. **Sub-Agent Support**: Register and call other agents as sub-agents
3. **LLM Integration**: Direct integration with language models
4. **Clean Event System**: Uses Event objects instead of complex MessageChunk system

- Agents orchestrate tools and other agents
- All execution follows the Executable protocol (run() → _do() → events)
"""

import asyncio
import json
from collections.abc import AsyncIterator
from functools import cached_property
from typing import TYPE_CHECKING, Any, Optional, Union

if TYPE_CHECKING:
    from ..llm.llm_protocol import LLMService
    from .conversation_memory import ConversationMemoryManager

from config.settings import (
    DEFAULT_AGENT_LLM_CONFIG,
    DEFAULT_ENABLE_PLANNING,
    DEFAULT_ENABLE_REFLECTION,
    DEFAULT_ENABLE_RETRIEVAL,
    DEFAULT_LLM_TIMEOUT,
    DEFAULT_MAX_REFLECTION_ATTEMPTS,
    DEFAULT_MAX_TURNS,
    DEFAULT_TOOL_BACKOFF_FACTOR,
    DEFAULT_TOOL_MAX_RETRIES,
    DEFAULT_TOOL_RETRY_DELAY,
    DEFAULT_TOOL_TIMEOUT,
)

# LLMService imported lazily to avoid circular imports
from ..llm.retry_manager import RetryManager
from ..logging.enhanced_logger import get_logger
from ..models.agent_models import AgentConfig
from ..models.enums import ExecutionType, MessageRole
from ..models.executable import Event, EventType, Executable, ExecutionContext
from ..services import ServiceRegistry
from ..tools.tool import Tool
from ..tools.tool_manager import ToolManager
from ..utils.kwargs_utils import build_call_id, build_llm_overrides_simple
from ..utils.serialization import json_serialize_fallback, serialize_tool_result

logger = get_logger()


class Agent(Executable):
    """
    Base Agent class that provides core agent capabilities.

    Agents can:
    - Register and execute tools
    - Register and call sub-agents
    - Maintain conversations with LLMs
    - Stream events for real-time updates

    All execution follows the Executable protocol with proper event streaming.
    """

    def _resolve_decorator_config(self, name: str | None, description: str | None, icon: str | None):
        """Helper to resolve configuration from decorator if not provided in constructor."""
        decorator_config = getattr(self.__class__, "_agent_config", {})

        return (
            name if name is not None else decorator_config.get("name"),
            (description if description is not None else decorator_config.get("description")),
            icon if icon is not None else decorator_config.get("icon"),
        )

    def _validate_llm_config(self, llm_config: dict[str, Any]) -> None:
        """Validate required LLM configuration keys exist."""
        required_keys = ["model", "temperature"]
        for key in required_keys:
            if key not in llm_config:
                raise ValueError(
                    f"Agent '{self.name}' missing required '{key}' in llm_config. Check DEFAULT_AGENT_LLM_CONFIG in config.py"
                )

    def __init__(
        self,
        name: str | None = None,
        description: str | None = None,
        icon: str | None = None,
        llm_service: Any | None = None,
        llm_config: dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        system_prompt: str | None = None,
        enable_retrieval: bool = DEFAULT_ENABLE_RETRIEVAL,
        enable_planning: bool = DEFAULT_ENABLE_PLANNING,
        enable_reflection: bool = DEFAULT_ENABLE_REFLECTION,
        max_reflection_attempts: int = DEFAULT_MAX_REFLECTION_ATTEMPTS,
        max_turns: int = DEFAULT_MAX_TURNS,
        max_conversation_messages: int = 50,
        target_conversation_messages: int = 30,
        preserve_recent_turns: int = 10,
        **config_overrides,
    ):
        """
        Initialize the Agent.

        Args:
            name: Agent name (uses class name if not provided)
            description: Agent description
            icon: Optional icon for UI
            llm_service: LLM service for conversation
            llm_config: LLM configuration (model, temperature, etc.)
            reasoning_effort: Default reasoning effort for this agent (minimal, low, medium, high)
            max_tokens: Maximum output tokens for this agent
            top_p: Nucleus sampling parameter (0.0 to 1.0)
            frequency_penalty: Repetition penalty (-2.0 to 2.0)
            presence_penalty: Topic diversity penalty (-2.0 to 2.0)
            system_prompt: Custom system prompt
            enable_retrieval: Enable retrieval capabilities
            enable_planning: Enable planning capabilities
            enable_reflection: Enable reflection capabilities
            max_turns: Maximum conversation turns before stopping (default from config)
            max_conversation_messages: Maximum total messages before pruning (default: 50)
            target_conversation_messages: Target number of messages after pruning (default: 30)
            preserve_recent_turns: Always preserve this many recent complete turns (default: 10)
            **config_overrides: Additional configuration overrides
        """
        # Resolve configuration from decorator if not provided
        name, description, icon = self._resolve_decorator_config(name, description, icon)

        super().__init__(name=name, description=description, icon=icon)

        # Properly merge llm_config with defaults from config.py
        merged_llm_config = DEFAULT_AGENT_LLM_CONFIG.copy()
        if llm_config:
            merged_llm_config.update(llm_config)

        # Store overrides for configuration building
        self._config_overrides = {
            "description": description,
            "icon": icon,
            "llm_config": merged_llm_config,
            "reasoning_effort": reasoning_effort,
            "max_tokens": max_tokens,
            "top_p": top_p,
            "frequency_penalty": frequency_penalty,
            "presence_penalty": presence_penalty,
            "system_prompt": system_prompt,
            "enable_retrieval": enable_retrieval,
            "enable_planning": enable_planning,
            "enable_reflection": enable_reflection,
            "max_reflection_attempts": max_reflection_attempts,
            "max_turns": max_turns,
            "max_conversation_messages": max_conversation_messages,
            "target_conversation_messages": target_conversation_messages,
            "preserve_recent_turns": preserve_recent_turns,
            **config_overrides,
        }

        # Timeout and retry configuration
        self._tool_timeout = getattr(self, "_tool_timeout", DEFAULT_TOOL_TIMEOUT)
        self._llm_timeout = getattr(self, "_llm_timeout", DEFAULT_LLM_TIMEOUT)

        self._tool_retry_config = None  # Lazy-loaded

        # Service overrides
        self._llm_service = llm_service

        # Initialization tracking
        self._initialized = False

        # Sub-agent registry (tools now managed by ToolManager only)
        self._sub_agents: dict[str, Agent] = {}

        # Database-driven architecture support
        self._db_agent_id: str | None = None  # Database agent ID (set by AgentFactory)
        self._sub_agent_ids: list[str] = []  # Sub-agent IDs for lazy loading
        self._sub_agents_cache: dict[str, Agent] = {}  # Cache for loaded sub-agents

        # Knowledge base management
        self._registered_knowledge_bases: list[str] = []

        # NOTE: Conversation history now managed via ExecutionContext for thread safety

    @property
    def role(self) -> ExecutionType:
        """Agents have AGENT role."""
        return ExecutionType.AGENT

    def _ensure_initialized(self) -> None:
        """Ensure agent is fully initialized before use, but don't require LLM service for basic operations."""
        if not self._initialized:
            # Initialize components that don't require LLM service
            _ = self.tool_manager
            # NOTE: Don't access self.config here - it will cache before __init__ completes
            # Config will be lazily loaded when first accessed

            # Auto-register capability tools if enabled
            self._register_capability_tools()

            # LLM service is optional for basic operations - only initialize when needed
            # Mark as initialized
            self._initialized = True

    def _register_capability_tools(self) -> None:
        """
        Register capability tools for this agent.

        Capability tools are only registered if at least one capability is enabled.
        This prevents unnecessary tool definitions from being sent to the LLM,
        improving performance and reducing token costs.

        The capability flags (enable_*) control:
        1. Whether capability tools are registered and available for LLM function calling
        2. Whether capabilities run automatically at their designated phases:
           - retrieval & planning: PRE-CONVERSATION (before main chat loop)
           - reasoning: POST-TOOL (after non-capability tool calls during conversation)
           - reflection: POST-RESPONSE (after LLM generates response)

        Uses shared tool instances from the global registry to prevent duplication.
        """
        # Performance optimization: Skip capability tool registration if ALL capabilities are disabled
        # This is especially important for sub-agents that don't need planning/reasoning/reflection
        has_any_capability = any([
            self.config.enable_retrieval,
            self.config.enable_planning,
            self.config.enable_reflection,
        ])
        
        if not has_any_capability:
            logger.debug(
                f"Skipping capability tool registration for '{self.name}' - all capabilities disabled"
            )
            # Still register agent-specific tools
            self._register_agent_specific_tools()
            return
        
        try:
            # Import the global registry
            from ..registry import global_tool_registry

            # Get all capability tools from the global registry
            capability_tools = global_tool_registry.get_capability_tools()

            if not capability_tools:
                # If no capability tools are registered yet, try to import them
                # This handles the case where this method is called before tools are loaded
                try:
                    from tools.internal import (
                        plan_update,
                        planning,
                        reasoning,
                        reflection,
                        retrieval,
                    )

                    # The import will trigger the decorators and register tools in global registry
                    # Now get them from the registry
                    capability_tools = global_tool_registry.get_capability_tools()
                except ImportError as e:
                    logger.warning(f"Failed to import capability tools for agent '{self.name}': {e}")
                    return

            # Register all available capability tools with this agent
            for capability_name, tool in capability_tools.items():
                # Check if tool is already registered to avoid duplicate registration warnings
                if not self.tool_manager.has_tool_id(tool.id):
                    self.tool_manager.register_tool(tool)
                    logger.debug(
                        f"Registered shared capability tool '{capability_name}' (ID: {tool.id}) for agent '{self.name}'"
                    )
                else:
                    logger.debug(f"Capability tool '{capability_name}' already registered for agent '{self.name}'")

        except Exception as e:
            logger.warning(f"Error registering capability tools for agent '{self.name}': {e}")

        # Also register agent-specific tools
        self._register_agent_specific_tools()

    def _register_agent_specific_tools(self) -> None:
        """
        Register agent-specific tools that are decorated with this agent's name.

        This automatically loads all tools that have been decorated with
        @tool(agent="ThisAgentName") from the global registry.
        """
        try:
            # Import the global registry
            from ..registry import global_tool_registry

            # Get all tools targeted to this specific agent
            agent_tools = global_tool_registry.get_tools_for_agent(self.name)

            # Register each tool with this agent
            for tool in agent_tools:
                # Check if tool is already registered to avoid duplicate registration warnings
                if not self.tool_manager.has_tool_id(tool.id):
                    self.tool_manager.register_tool(tool)
                    logger.debug(
                        f"Registered agent-specific tool '{tool.name}' (ID: {tool.id}) for agent '{self.name}'"
                    )
                else:
                    logger.debug(f"Agent-specific tool '{tool.name}' already registered for agent '{self.name}'")

        except Exception as e:
            logger.warning(f"Error registering agent-specific tools for agent '{self.name}': {e}")

    def reload_tools_from_registry(self) -> int:
        """
        Reload agent-specific tools from the global registry.

        This is useful when tools are registered after agent initialization.
        Returns the number of new tools registered.
        """
        logger.info(
            f"🔄 Reloading tools for agent '{self.name}' - current tools: {len(self.tool_manager.list_tools())}"
        )
        try:
            # Import the global registry
            from ..registry import global_tool_registry

            # Get all tools targeted to this specific agent
            agent_tools = global_tool_registry.get_tools_for_agent(self.name)

            # Count new tools registered
            new_tools_count = 0

            # Register each tool with this agent
            for tool in agent_tools:
                # Check if tool is already registered
                if not self.tool_manager.has_tool_id(tool.id):
                    self.tool_manager.register_tool(tool)
                    logger.debug(f"Reloaded agent-specific tool '{tool.name}' (ID: {tool.id}) for agent '{self.name}'")
                    new_tools_count += 1
                else:
                    logger.debug(f"Agent-specific tool '{tool.name}' already registered for agent '{self.name}'")

            if new_tools_count > 0:
                logger.info(f"Reloaded {new_tools_count} new tools for agent '{self.name}'")

            final_tool_count = len(self.tool_manager.list_tools())
            logger.info(f"✅ Agent '{self.name}' now has {final_tool_count} total tools after reload")

            return new_tools_count

        except Exception as e:
            logger.warning(f"Error reloading tools for agent '{self.name}': {e}")
            return 0

    @cached_property
    def config(self) -> AgentConfig:
        """Build configuration from decorator + overrides."""
        decorator_config = getattr(self.__class__, "_agent_config", {})

        # Extract only config-related keys (filter out internal keys like agent_class, agent_type, etc.)
        config_keys = {
            "description",
            "icon",
            "llm_config",
            "system_prompt",
            "custom_instructions",
            "additional_context",
            "examples",
            "enable_planning",
            "enable_reflection",
            "enable_retrieval",
            "max_reflection_attempts",
            "knowledge_bases",
            "max_turns",  # Added to support max_turns configuration
            # LLM generation parameters
            "reasoning_effort",
            "max_tokens",
            "top_p",
            "frequency_penalty",
            "presence_penalty",
            # Memory management parameters
            "max_conversation_messages",
            "target_conversation_messages",
            "preserve_recent_turns",
            # Capability-specific configurations
            "planning_config",
            "reasoning_config",
            "reflection_config",
            "retrieval_config",
        }
        
        # Filter both decorator config and overrides to only include valid AgentConfig keys
        filtered_decorator_config = {k: v for k, v in decorator_config.items() if k in config_keys}
        # Only include non-None values from overrides (don't override decorator values with None)
        config_overrides = {k: v for k, v in self._config_overrides.items() if k in config_keys and v is not None}

        config_data = {
            "name": self.name,
            **filtered_decorator_config,  # Start with decorator values (filtered)
            **config_overrides,  # Override with constructor values (filtered, non-None only)
        }

        return AgentConfig(**config_data)

    @cached_property
    def tool_manager(self) -> ToolManager:
        """Get tool manager, creating if needed."""
        return ToolManager(agent_name=self.name)

    @cached_property
    def llm_service(self) -> "LLMService":
        """Get LLM service, lazy-loaded with auto-initialization."""
        # Check if explicitly provided in constructor
        if self._llm_service is not None:
            return self._llm_service

        # Try to get from registry first
        try:
            from ..llm.llm_protocol import (
                LLMService,  # Lazy import to avoid circular dependency
            )

            return ServiceRegistry.get("llm_service", LLMService)
        except ValueError:
            # Service not found - auto-initialize it
            return self._auto_initialize_llm_service()

    @cached_property
    def memory_manager(self) -> "ConversationMemoryManager":
        """Get conversation memory manager with cached configuration."""
        from .conversation_memory import ConversationMemoryManager, MemoryConfig

        # Initialize memory manager with configurable limits
        memory_config = MemoryConfig(
            max_total_messages=getattr(self.config, "max_conversation_messages", 50),
            target_messages=getattr(self.config, "target_conversation_messages", 30),
            preserve_recent_turns=getattr(self.config, "preserve_recent_turns", 10),
            preserve_system_messages=True,
            preserve_tool_call_context=True,
            max_consecutive_tool_calls=5,
        )

        return ConversationMemoryManager(memory_config)

    def _auto_initialize_llm_service(self) -> "LLMService":
        """Auto-initialize LLM service using configured defaults (supports 100+ providers via LiteLLM)."""
        # Use configured default model (supports all LiteLLM providers)
        from config.settings import DEFAULT_AGENT_LLM_MODEL
        from ..llm.litellm_service import LiteLLMService

        # Create LiteLLM service with configured defaults
        # LiteLLM will automatically handle API key validation for the specific provider
        llm_service = LiteLLMService(default_model=DEFAULT_AGENT_LLM_MODEL)

        # Register it in ServiceRegistry for future use
        ServiceRegistry.register("llm_service", llm_service)

        return llm_service

    def _has_llm_service(self) -> bool:
        """Check if LLM service is available without triggering initialization."""
        if self._llm_service is not None:
            return True
        try:
            from ..llm.llm_protocol import (
                LLMService,  # Lazy import to avoid circular dependency
            )

            ServiceRegistry.get("llm_service", LLMService)
            return True
        except ValueError:
            return False

    @property
    def llm_config(self) -> dict[str, Any]:
        """Get LLM configuration."""
        return self.config.llm_config

    @property
    def identifier(self) -> str:
        """Get the unique identifier for this agent from the registry."""
        return getattr(self, "_registry_id", None) or f"agent_{self.name}"

    @cached_property
    def system_prompt(self) -> str:
        """Get the agent system prompt."""
        # Check if user provided a custom system prompt
        if self.config.system_prompt:
            return self.config.system_prompt

        # Check for saved prompt builder configuration
        try:
            from app.endpoints.prompts import _saved_configurations

            # Check if this agent has a saved prompt configuration
            agent_config_key = self.identifier
            if agent_config_key in _saved_configurations:
                config = _saved_configurations[agent_config_key]

                # Use the enhanced prompt builder with saved configuration
                from framework.prompts.api import build_prompt_preview

                result = build_prompt_preview(
                    agent_name=self.name,
                    selected_blocks=config.get("selected_blocks", []),
                    include_datetime=config.get("include_datetime", True),
                    include_tools=config.get("include_tools", True),
                    custom_instructions=config.get("custom_instructions"),
                    block_overrides=config.get("block_overrides"),
                    custom_blocks=config.get("custom_blocks"),
                    block_order=config.get("block_order"),
                    agent_instance=self,
                )
                return result.get("full_prompt", result.get("preview", ""))

        except Exception as e:
            # If anything goes wrong with prompt builder config, fall back to default
            logger.debug(f"Failed to load prompt builder config for agent {self.name}: {e}")

        # Always use modular prompt builder via compatibility entrypoint
        from framework.prompts.system_prompts import get_system_prompt

        return get_system_prompt(
            agent_name=self.name,
            tool_manager=self.tool_manager,
            examples=self.config.examples,
            custom_instructions=self.config.custom_instructions,
            additional_context=self.config.additional_context,
            include_date=True,
            use_modular_system=True,
        )

    @property
    def tool_retry_config(self) -> dict[str, Any]:
        """Get tool retry configuration."""
        if self._tool_retry_config is None:
            from ..models.core_models import RetryStrategy

            self._tool_retry_config = RetryManager.configure_retry(
                strategy=RetryStrategy.EXPONENTIAL,
                max_retries=DEFAULT_TOOL_MAX_RETRIES,
                retry_delay=DEFAULT_TOOL_RETRY_DELAY,
                backoff_factor=DEFAULT_TOOL_BACKOFF_FACTOR,
            )
        return self._tool_retry_config

    def register_tool(self, tool: "Tool") -> None:
        """
        Register a tool for this agent to use.

        Args:
            tool: Tool instance to register
        """
        # Ensure initialized before tool operations
        self._ensure_initialized()

        if not hasattr(tool, "name") or not tool.name:
            raise ValueError(f"Tool must have a name: {tool}")

        if not hasattr(tool, "id") or not tool.id:
            raise ValueError(f"Tool must have an ID: {tool}")

        # Check for duplicates using tool ID (allows same-named tools with different IDs)
        if self.tool_manager.has_tool_id(tool.id):
            raise ValueError(
                f"Duplicate tool ID: Tool with ID '{tool.id}' is already registered for agent '{self.name}'."
            )

        # Register in ToolManager only (consolidated registry)
        self.tool_manager.register_tool(tool)

    def register_tools(self, tools: list["Tool"]) -> None:
        """
        Register multiple tools for this agent to use.

        Args:
            tools: List of Tool instances to register
        """
        for tool in tools:
            self.register_tool(tool)

    def register_sub_agent(self, agent: "Agent") -> None:
        """
        Register a sub-agent that this agent can call.

        This method handles both decorated and undecorated sub-agents,
        ensuring they're properly registered as tools with the tool manager.

        Args:
            agent: Agent instance to register as sub-agent
        """
        # Ensure initialized before agent operations
        self._ensure_initialized()

        if not hasattr(agent, "name") or not agent.name:
            raise ValueError(f"Agent must have a name: {agent}")

        # Check for duplicates - raise error for duplicate registration
        if agent.name in self._sub_agents:
            raise ValueError(f"Sub-agent '{agent.name}' is already registered for agent '{self.name}'")

        # Store in local registry for direct access
        self._sub_agents[agent.name] = agent

        # Register as tool with tool manager if it's a SubAgent
        from ..agents.sub_agent import SubAgent

        if isinstance(agent, SubAgent):
            # This is a SubAgent - register it as a tool
            from ..models.enums import ExecutionType
            from ..tools.tool import Tool

            # Create a tool wrapper for the sub-agent that streams all nested events
            async def sub_agent_tool_wrapper(
                message: str = "",
                additional_context: str = "",
                parent_call_id: str | None = None,
                root_call_id: str | None = None,
                verbose: bool = True,
                conversation_id: str | None = None,
                message_id: str | None = None,
                reset_conversation_history: bool | None = None,
                **kwargs,
            ):
                """Wrapper to call sub-agent as a tool and stream all nested events."""
                final_result = None

                # Execute the sub-agent using execute_as_tool and yield all events
                # This enables full observability of nested tool calls in the frontend
                async for event in agent.execute_as_tool(
                    message=message,
                    additional_context=additional_context,
                    parent_call_id=parent_call_id,
                    root_call_id=root_call_id,
                    verbose=verbose,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    reset_conversation_history=reset_conversation_history,
                    **kwargs,
                ):
                    # Yield each event for frontend observability
                    yield event

                    # Capture final result from sub-agent END event
                    if (
                        event.type == EventType.END
                        and event.call_id.startswith("sub_agent_")
                        and isinstance(event.content, dict)
                        and "result" in event.content
                    ):
                        final_result = event.content["result"]

                # Yield the result as raw content so Tool wraps it in DELTA with wrapper's call_id
                if final_result is not None:
                    yield final_result

            # Get the tool schema from the sub-agent
            tool_schema = agent.tool_schema

            # Get approval configuration from sub-agent decorator
            approval_config = None
            if hasattr(agent.__class__, "_agent_config"):
                agent_config = agent.__class__._agent_config
                approval_config = agent_config.get("approval_config")

            # Create tool instance
            sub_agent_tool = Tool(
                func=sub_agent_tool_wrapper,
                name=agent.name,
                description=agent.description or f"Sub-agent: {agent.name}",
                callable_type=ExecutionType.SUB_AGENT,
                args_schema=tool_schema,
                icon=getattr(agent, "icon", None),  # Preserve sub-agent icon
                sub_agent_instance=agent,  # Store reference to the sub-agent instance
                approval_config=approval_config,  # Add approval configuration
            )

            # Register with tool manager
            self.tool_manager.register_tool(sub_agent_tool)

            logger.debug(f"Registered sub-agent '{agent.name}' as tool with agent '{self.name}'")
        else:
            logger.debug(f"Registered agent '{agent.name}' as sub-agent (not tool-callable) with agent '{self.name}'")

    def register_sub_agents(self, agents: list[Any]) -> None:
        """
        Register multiple sub-agents for this agent to use.

        Args:
            agents: List of Agent or SubAgent instances to register as sub-agents
        """
        for agent in agents:
            self.register_sub_agent(agent)

    def list_tools(self) -> list[str]:
        """List all registered tool names."""
        try:
            # Ensure initialized before accessing tool_manager
            self._ensure_initialized()
            return self.tool_manager.list_tools(format="names")
        except Exception as e:
            logger.warning(f"Failed to list tools for agent '{self.name}': {e}")
            return []

    def list_sub_agents(self) -> list[str]:
        """List all registered sub-agent names."""
        return list(self._sub_agents.keys())

    def get_tools(self) -> list:
        """Return all registered tool objects."""
        return self.tool_manager.list_tools(format="objects")

    def get_sub_agents(self) -> list:
        """Return all registered sub-agent objects."""
        return list(self._sub_agents.values())

    def get_sub_agent_by_identifier(self, identifier: str) -> Optional["Agent"]:
        """
        Get a sub-agent by name or ID.

        WARNING: This is a SYNCHRONOUS method that only returns already-loaded sub-agents.
        For database-driven architecture, use `await get_sub_agent(agent_id)` instead.

        Args:
            identifier: Sub-agent name or ID (UUID)

        Returns:
            Sub-agent instance if found in cache, None otherwise
        """
        # Database-driven architecture: check cache first
        if hasattr(self, "_sub_agents_cache") and identifier in self._sub_agents_cache:
            return self._sub_agents_cache.get(identifier)

        # Check cache by matching agent IDs
        if hasattr(self, "_sub_agents_cache"):
            for sub_agent in self._sub_agents_cache.values():
                if hasattr(sub_agent, "_db_agent_id") and sub_agent._db_agent_id == identifier:
                    return sub_agent
                if hasattr(sub_agent, "name") and sub_agent.name == identifier:
                    return sub_agent

        # Old architecture: lookup by name (sub-agents are stored by name)
        if identifier in self._sub_agents:
            return self._sub_agents.get(identifier)

        # Fallback: lookup by ID across registered sub-agents
        for sub_agent in self._sub_agents.values():
            if hasattr(sub_agent, "id") and getattr(sub_agent, "id", None) == identifier:
                return sub_agent

        return None

    def register_sub_agent_id(self, agent_id: str) -> None:
        """
        Register a sub-agent ID for lazy loading (database-driven architecture).

        This method stores the agent ID without loading the full agent instance.
        The agent will be loaded on-demand when accessed via get_sub_agent().

        Args:
            agent_id: Database UUID of the sub-agent
        """
        if agent_id not in self._sub_agent_ids:
            self._sub_agent_ids.append(agent_id)

    async def get_sub_agent(self, agent_id: str) -> Optional["Agent"]:
        """
        Lazy load a sub-agent by ID (database-driven architecture).

        This method loads the sub-agent from database on first access,
        then caches it for subsequent calls.

        Args:
            agent_id: Database UUID of the sub-agent

        Returns:
            Loaded agent instance or None if not found

        Raises:
            ImportError: If AgentFactory is not available
        """
        # Check cache first
        if agent_id in self._sub_agents_cache:
            return self._sub_agents_cache[agent_id]

        # Load from database using AgentFactory
        try:
            from framework.agents.agent_factory import AgentFactory

            sub_agent = await AgentFactory.create_from_db(agent_id, llm_service=self._llm_service)
            if sub_agent:
                self._sub_agents_cache[agent_id] = sub_agent
                return sub_agent
            return None

        except Exception as e:
            from framework.logging.enhanced_logger import get_logger

            logger = get_logger(__name__)
            logger.error(f"Failed to load sub-agent {agent_id}: {e}")
            return None

    def list_sub_agent_ids(self) -> list[str]:
        """
        List registered sub-agent IDs (database-driven architecture).

        Returns:
            List of sub-agent database UUIDs
        """
        return self._sub_agent_ids.copy()

    @cached_property
    def get_tool_definitions(self) -> list[dict[str, Any]]:
        """Get OpenAI-compatible tool definitions for registered tools."""
        tools = self.tool_manager.get_openai_tools()
        logger.debug(f"get_tool_definitions for '{self.name}': returning {len(tools)} tools")
        return tools

    def get_capabilities(self) -> dict[str, bool]:
        """
        Get agent capabilities with safe fallback.

        Returns:
            Dictionary of capability flags
        """
        try:
            return {
                "retrieval": getattr(self.config, "enable_retrieval", False),
                "planning": getattr(self.config, "enable_planning", False),
                "reflection": getattr(self.config, "enable_reflection", False),
            }
        except Exception as e:
            logger.warning(f"Failed to get capabilities for agent '{self.name}': {e}")
            return {
                "retrieval": False,
                "planning": False,
                "reflection": False,
            }

    # --- Knowledge Base Management ---
    async def register_knowledge_base(self, knowledge_base) -> None:
        """
        Register a knowledge base with this agent.

        Args:
            knowledge_base: KnowledgeBase instance to register with this agent
        """
        # Import here to avoid circular dependency
        from ..knowledge.knowledge_base import KnowledgeBase

        # Validate that it's a KnowledgeBase instance
        if not isinstance(knowledge_base, KnowledgeBase):
            raise ValueError(f"Expected KnowledgeBase instance, got {type(knowledge_base)}")

        # Register by name
        name = knowledge_base.name
        if name not in self._registered_knowledge_bases:
            self._registered_knowledge_bases.append(name)

    def list_knowledge_bases(self) -> list[str]:
        """
        List knowledge bases available to this agent.

        Returns:
            List of KB names
        """
        try:
            # If agent has specific KBs registered, return those
            if self._registered_knowledge_bases:
                return self._registered_knowledge_bases.copy()

            # Otherwise return all global KBs
            try:
                from ..knowledge.knowledge_base import KnowledgeBase

                all_kbs = KnowledgeBase.list()
                return [kb.name for kb in all_kbs if hasattr(kb, "name")]
            except ImportError:
                logger.debug("KnowledgeBase module not available")
                return []
            except Exception as e:
                logger.warning(f"Failed to retrieve global knowledge bases: {e}")
                return []
        except Exception as e:
            logger.warning(f"Failed to list knowledge bases for agent '{self.name}': {e}")
            return []

    # --- Individual Capability Methods ---

    async def plan(
        self,
        query: str,
        conversation_history: list[dict[str, Any]] | None = None,
        call_id: str | None = None,
        verbose: bool | None = None,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
        model_override: str | None = None,
        temperature_override: float | None = None,
    ) -> AsyncIterator[Event]:
        """
        Execute planning capability directly.

        Args:
            query: The user query to plan for
            conversation_history: Optional conversation history to include
            call_id: Optional call ID to use for the planning execution
            verbose: Optional verbose setting (inherits from parent context if not provided)
            parent_call_id: Optional parent call ID for proper call hierarchy
            root_call_id: Optional root call ID for proper call hierarchy
            conversation_id: Optional conversation ID (inherits from parent context if not provided)
            message_id: Optional message ID (inherits from parent context if not provided)

        Yields:
            Events from planning execution
        """
        # Get the planning tool directly and call it
        tool = self.tool_manager.get_tool("planning")
        if tool is None:
            raise ValueError("Planning tool not found")

        arguments = {
            "query": query,
            "conversation_history": conversation_history or [],
            "agent_name": self.name,
        }

        # Pass UI overrides into tool context for LLM config
        llm_config_override = build_llm_overrides_simple(
            model=model_override,
            temperature=temperature_override,
        )

        async for event in tool.run(
            input=json.dumps(arguments, default=json_serialize_fallback),
            call_id=call_id or build_call_id("planning"),
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            stream=True,
            verbose=verbose if verbose is not None else False,
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=conversation_history or [],
            _context=({"llm_config_override": llm_config_override} if llm_config_override else {}),
        ):
            yield event

    async def retrieve(
        self,
        query: str,
        conversation_history: list[dict[str, Any]] | None = None,
        call_id: str | None = None,
        verbose: bool | None = None,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
    ) -> AsyncIterator[Event]:
        """
        Execute retrieval capability directly.

        Args:
            query: The user query to retrieve information for
            conversation_history: Optional conversation history to include
            call_id: Optional call ID to use for the retrieval execution
            verbose: Optional verbose setting (inherits from parent context if not provided)
            parent_call_id: Optional parent call ID for proper call hierarchy
            root_call_id: Optional root call ID for proper call hierarchy
            conversation_id: Optional conversation ID (inherits from parent context if not provided)
            message_id: Optional message ID (inherits from parent context if not provided)

        Yields:
            Events from retrieval execution
        """
        # Get the retrieval tool directly and call it
        tool = self.tool_manager.get_tool("retrieval")
        if tool is None:
            raise ValueError("Retrieval tool not found")

        arguments = {
            "query": query,
            "conversation_history": conversation_history or [],
            "agent_name": self.name,
        }

        async for event in tool.run(
            input=json.dumps(arguments, default=json_serialize_fallback),
            call_id=call_id or build_call_id("retrieval"),
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            stream=True,
            verbose=verbose if verbose is not None else False,
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=conversation_history or [],
        ):
            yield event


    async def reflect(
        self,
        response: str,
        original_query: str,
        conversation_history: list[dict[str, Any]] | None = None,
        call_id: str | None = None,
        verbose: bool | None = None,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
        model_override: str | None = None,
        temperature_override: float | None = None,
    ) -> AsyncIterator[Event]:
        """
        Execute reflection capability directly.

        Args:
            response: The response to reflect on
            original_query: The original user query
            conversation_history: Optional conversation history to include
            call_id: Optional call ID to use for the reflection execution
            verbose: Optional verbose setting (inherits from parent context if not provided)
            parent_call_id: Optional parent call ID for proper call hierarchy
            root_call_id: Optional root call ID for proper call hierarchy
            conversation_id: Optional conversation ID (inherits from parent context if not provided)
            message_id: Optional message ID (inherits from parent context if not provided)

        Yields:
            Events from reflection execution
        """
        # Get the reflection tool directly and call it
        tool = self.tool_manager.get_tool("reflection")
        if tool is None:
            raise ValueError("Reflection tool not found")

        arguments = {
            "response": response,
            "original_query": original_query,
            "conversation_history": conversation_history or [],
            "agent_name": self.name,
        }

        # Pass UI overrides into tool context for LLM config
        llm_config_override = build_llm_overrides_simple(
            model=model_override,
            temperature=temperature_override,
        )

        async for event in tool.run(
            input=json.dumps(arguments, default=json_serialize_fallback),
            call_id=call_id or build_call_id("reflection"),
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            stream=True,
            verbose=verbose if verbose is not None else False,
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=conversation_history or [],
            _context=({"llm_config_override": llm_config_override} if llm_config_override else {}),
        ):
            yield event

    async def call_tool(
        self,
        tool_or_name: Union[str, "Tool"],
        arguments: dict[str, Any],
        context: ExecutionContext | None = None,
    ) -> AsyncIterator[Event]:
        """
        Call a tool directly and stream its events.

        Args:
            tool_or_name: Either a tool name (str) for registered tools, or a Tool object
            arguments: Dictionary of arguments to pass to the tool
            context: Optional execution context (creates minimal one if not provided)

        Yields:
            Events from tool execution

        Examples:
            # Using registered tool by name
            async for event in agent.call_tool("calculator", {"operation": "add", "a": 5, "b": 3}):

            # Using tool object directly
            tool = Tool(name="my_tool", func=lambda x: x * 2)
            async for event in agent.call_tool(tool, {"x": 5}):
        """
        # Ensure initialized
        self._ensure_initialized()

        # Handle both tool object and tool name
        if isinstance(tool_or_name, str):
            # Look up registered tool by name
            tool = self.tool_manager.get_tool(tool_or_name)
            if tool is None:
                raise ValueError(f"Tool '{tool_or_name}' not found. Available tools: {self.list_tools()}")
            tool_name = tool_or_name
        else:
            # Use tool object directly
            tool = tool_or_name
            tool_name = tool.name

        # Create minimal context if not provided
        if context is None:
            tool_call_id = build_call_id("tool")
            context = ExecutionContext(
                call_id=tool_call_id,
                parent_call_id=None,
                root_call_id=None,
                stream=True,
                verbose=False,
                conversation_id=build_call_id("tool"),
                message_id=build_call_id("tool"),
                conversation_history=[],
            )

        # Call the tool directly via run() - let errors bubble up
        async for event in tool.run(
            input=json.dumps(arguments, default=json_serialize_fallback),
            call_id=build_call_id(f"tool_{tool_name}"),
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            stream=context.stream,
            verbose=context.verbose,
            conversation_id=context.conversation_id,
            message_id=context.message_id,
            conversation_history=getattr(context, "conversation_history", []),
        ):
            yield event

    async def call_sub_agent(
        self,
        agent_name: str,
        message: str,
        context: ExecutionContext,
        conversation_history: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[Event]:
        """
        Call a registered sub-agent and stream its events.

        Args:
            agent_name: Name of the sub-agent to call
            message: Message to send to the sub-agent
            context: Execution context
            conversation_history: Optional conversation history to pass to sub-agent

        Yields:
            Events from sub-agent execution
        """
        # Get sub-agent from local registry
        if agent_name not in self._sub_agents:
            raise ValueError(f"Sub-agent '{agent_name}' not found")

        sub_agent = self._sub_agents[agent_name]

        # Call the sub-agent directly via run() - let errors bubble up
        async for event in sub_agent.run(
            input=message,
            call_id=build_call_id("subagent"),
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            stream=context.stream,
            verbose=context.verbose,  # Use same verbose setting as parent agent
            conversation_id=context.conversation_id,
            message_id=context.message_id,
            conversation_history=conversation_history,
        ):
            yield event

    async def chat(
        self,
        messages: list[dict[str, Any]],
        context: ExecutionContext,
        model_override: str | None = None,
        temperature_override: float | None = None,
        effective_capabilities: dict[str, bool] | None = None,
        max_tokens_override: int | None = None,
        top_p_override: float | None = None,
        frequency_penalty_override: float | None = None,
        presence_penalty_override: float | None = None,
        reasoning_effort: str | None = None,
        selected_tools: list[str] | None = None,
    ) -> AsyncIterator[Event]:
        """
        Have a conversation with the LLM and stream the response.

        Args:
            messages: List of messages in OpenAI format
            context: Execution context
            model_override: Override LLM model for this request
            temperature_override: Override LLM temperature for this request
            max_tokens_override: Override max tokens for this request
            top_p_override: Override top_p for this request
            frequency_penalty_override: Override frequency penalty for this request
            presence_penalty_override: Override presence penalty for this request
            reasoning_effort: Override reasoning effort for this request
            selected_tools: List of tool names/IDs to filter available tools, None for all tools

        Yields:
            Events with LLM response tokens
        """
        # DEBUG: Log selected_tools parameter
        logger.info(f"🔍 chat() called with selected_tools={selected_tools} (type={type(selected_tools)})")

        # Get tools if available - apply filtering if selected_tools is provided
        # IMPORTANT: Empty list [] means "no tools", None means "all tools", ["all"] means "all tools"
        if selected_tools is not None and len(selected_tools) > 0:
            # Check if "all" is requested (UI sends ["all"] to mean "use all tools")
            if selected_tools == ["all"] or "all" in selected_tools:
                logger.info(f"🔧 selected_tools=['all'] detected - using ALL {len(self.tool_manager.list_tools())} tools")
                tools = self.get_tool_definitions
            else:
                # Strip agent name prefix if present (format: 'AgentName::tool_name')
                # The UI sends tools in the format 'MainAgent::get_current_weather'
                # but filtering expects just 'get_current_weather'
                normalized_tools = []
                for tool_id in selected_tools:
                    if isinstance(tool_id, str) and "::" in tool_id:
                        # Strip the agent prefix
                        normalized_tools.append(tool_id.split("::", 1)[1])
                    else:
                        normalized_tools.append(tool_id)

                logger.info(f"   Normalized {len(selected_tools)} tools: {normalized_tools[:5]}...")
                tools = self.tool_manager.get_filtered_tool_definitions(tool_filter=normalized_tools)
                logger.info(
                    f"Using filtered tools for agent '{self.name}': {len(tools)} tools selected from {len(self.tool_manager.list_tools())} total",
                    agent=self.name,
                    selected_tools=selected_tools,
                    filtered_count=len(tools),
                    total_count=len(self.tool_manager.list_tools()),
                )
        elif selected_tools is not None and len(selected_tools) == 0:
            # Empty list explicitly means no tools
            tools = []
            logger.warning(
                f"⚠️ selected_tools=[] - explicitly disabling all tools for agent '{self.name}'",
                agent=self.name,
            )
        else:
            # None or not provided - use all tools
            tools = self.get_tool_definitions
            logger.info(
                f"🔧 TOOLS FOR LLM: Agent '{self.name}' has {len(tools)} tools. "
                f"First 5: {[t['function']['name'] for t in tools[:5]] if tools else 'none'}",
                agent=self.name,
                tool_count=len(tools),
            )

        # IMPORTANT: Capability tools always remain available for LLM tool-calling.
        # The capability flags only control automatic execution phases elsewhere.

        # Add system prompt if not already present
        if not messages or messages[0].get("role") != MessageRole.SYSTEM:
            messages.insert(0, {"role": MessageRole.SYSTEM, "content": self.system_prompt})

        # Get LLM config with overrides
        llm_config = self.llm_config.copy()
        original_model = llm_config["model"]
        original_temp = llm_config["temperature"]

        if model_override:
            llm_config["model"] = model_override
        if temperature_override is not None:
            llm_config["temperature"] = temperature_override

        # Log model selection for debugging
        logger.debug(
            f"Agent {self.name} using model '{llm_config['model']}' (override: {model_override}, default: {original_model}) with temperature {llm_config['temperature']} (override: {temperature_override}, default: {original_temp})"
        )

        # Validate required configuration keys exist
        self._validate_llm_config(llm_config)

        # Log what we're about to send to LLM for debugging
        tool_choice = "auto" if tools else "none"
        logger.info(
            f"🚀 CALLING LLM: model={llm_config['model']}, tools={len(tools) if tools else 0}, "
            f"tool_choice={tool_choice}, temp={llm_config['temperature']}"
        )
        if not tools:
            logger.error(f"❌ NO TOOLS being passed to LLM for agent '{self.name}'!")
        elif len(tools) < 10:
            logger.warning(f"⚠️ Only {len(tools)} tools for LLM (expected 40+)")
        else:
            # Log sample of tool names being passed
            tool_names = [t.get("function", {}).get("name", "unknown") for t in tools[:5]]
            logger.info(f"📋 Sample tools being passed: {tool_names} (showing 5/{len(tools)})")

        # Create streaming chat completion with timeout (LLM service has its own retry)
        stream_generator = await asyncio.wait_for(
            self.llm_service.create_chat_completion(
                messages=messages,
                model=llm_config["model"],
                temperature=llm_config["temperature"],
                stream=True,
                tools=tools,
                tool_choice=tool_choice,
                context=context,
                max_tokens=max_tokens_override,
                top_p=top_p_override,
                frequency_penalty=frequency_penalty_override,
                presence_penalty=presence_penalty_override,
                reasoning_effort=reasoning_effort,
            ),
            timeout=self._llm_timeout,
        )

        # Stream the response
        content_buffer = ""
        tool_calls_buffer = {}

        # Handle the stream generator - let errors bubble up naturally
        async for chunk in stream_generator:  # type: ignore
            if not getattr(chunk, "choices", None):
                continue

            choice = chunk.choices[0]
            delta = getattr(choice, "delta", None) or getattr(choice, "message", None) or type("D", (), {})()

            # Handle content streaming
            if getattr(delta, "content", None):
                content_buffer += delta.content
                yield Event.delta(
                    call_id=context.call_id,
                    content=delta.content,
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    metadata=context.metadata,
                )

            # Handle tool calls streaming
            if getattr(delta, "tool_calls", None):
                logger.info(f"🔧 Agent received tool call delta: {delta.tool_calls}")
                self._process_tool_call_deltas(delta.tool_calls, tool_calls_buffer)

            # Handle completion
            if getattr(choice, "finish_reason", None):
                break

        # Log final tool calls buffer for debugging
        tool_calls_list = list(tool_calls_buffer.values())
        logger.info(f"🔧 Final tool_calls_buffer contains {len(tool_calls_list)} tool calls: {tool_calls_list}")

        # Return the final response
        yield Event.delta(
            call_id=context.call_id,
            content={
                "final_response": content_buffer,
                "tool_calls": tool_calls_list,
            },
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
        )

    def _process_tool_call_deltas(self, tool_call_deltas, tool_calls_buffer: dict[str, dict]) -> None:
        """
        Process tool call deltas from OpenAI streaming response.

        Args:
            tool_call_deltas: List of tool call delta objects from OpenAI
            tool_calls_buffer: Dictionary to accumulate complete tool calls
        """
        if not tool_call_deltas:
            return

        for delta in tool_call_deltas:
            try:
                # Handle deltas with null IDs by appending to the last tool call
                if not delta.id and delta.function and delta.function.arguments and tool_calls_buffer:
                    last_id = list(tool_calls_buffer.keys())[-1]
                    tool_calls_buffer[last_id]["function"]["arguments"] += delta.function.arguments
                    continue

                # Initialize or update tool call entry
                if delta.id not in tool_calls_buffer:
                    tool_calls_buffer[delta.id] = {
                        "id": delta.id,
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    }

                # Update function details
                if delta.function:
                    if delta.function.name:
                        tool_calls_buffer[delta.id]["function"]["name"] += delta.function.name
                    if delta.function.arguments:
                        tool_calls_buffer[delta.id]["function"]["arguments"] += delta.function.arguments

            except Exception as e:
                # Log but don't fail the whole process
                import logging

                logging.warning(f"Error processing tool call delta: {e}. Skipping delta.")
                continue

        # Remove only invalid tool calls (missing function name)
        invalid_ids = [
            tool_call_id
            for tool_call_id, tool_call_data in tool_calls_buffer.items()
            if not tool_call_data.get("function", {}).get("name")
        ]
        for tool_call_id in invalid_ids:
            del tool_calls_buffer[tool_call_id]

    async def _execute_tool_calls(
        self,
        tool_calls: list[dict[str, Any]],
        context: ExecutionContext,
        content: str = "",
        model_override: str | None = None,
        temperature_override: float | None = None,
        max_tokens_override: int | None = None,
        top_p_override: float | None = None,
        frequency_penalty_override: float | None = None,
        presence_penalty_override: float | None = None,
        reasoning_effort: str | None = None,
        effective_capabilities: dict[str, bool] | None = None,
    ) -> AsyncIterator[Event]:
        """
        Execute tool calls concurrently and stream events to client.

        Args:
            tool_calls (list[dict[str, Any]]): List of tool calls in OpenAI format.
            context (ExecutionContext): The execution context for the current run.
            content (str, optional): Assistant message content before tool calls.
            model_override (str | None, optional): LLM model override to pass to sub-agents.
            temperature_override (float | None, optional): Temperature override to pass to sub-agents.
            max_tokens_override (int | None, optional): Max tokens override for sub-agents.
            top_p_override (float | None, optional): Top-p (nucleus sampling) override for sub-agents.
            frequency_penalty_override (float | None, optional): Frequency penalty override for sub-agents.
            presence_penalty_override (float | None, optional): Presence penalty override for sub-agents.
            reasoning_effort (str | None, optional): Reasoning effort label override for tool calls.
            effective_capabilities (dict[str, bool] | None, optional): Overridden capability toggles for the tool execution.

        Yields:
            Event: Events from tool execution (tools emit their own events)
        """
        if not tool_calls:
            return

        # Add assistant message with tool calls to conversation history FIRST
        # This ensures OpenAI's required conversation format is maintained
        context.conversation_history.append(
            {
                "role": MessageRole.ASSISTANT,
                "content": content,
                "tool_calls": tool_calls,
            }
        )
        
        # Save initial assistant message with tool_calls to database
        # We'll update it with final content after tools complete
        assistant_message_id = f"msg_asst_{context.call_id}"
        if context.conversation_id:
            try:
                from framework.services.conversation_service import ConversationService
                from datetime import datetime
                
                # Build LLM params snapshot
                llm_params_snapshot = {
                    "model": model_override or self.config.llm_config.get("model", "unknown"),
                    "temperature": temperature_override or self.config.llm_config.get("temperature", 0.7),
                    "max_tokens": max_tokens_override or self.config.max_tokens,
                    "top_p": top_p_override or self.config.top_p,
                    "frequency_penalty": frequency_penalty_override or self.config.frequency_penalty,
                    "presence_penalty": presence_penalty_override or self.config.presence_penalty,
                    "reasoning_effort": reasoning_effort or self.config.reasoning_effort,
                    "capabilities": effective_capabilities or {
                        "enable_retrieval": self.config.enable_retrieval,
                        "enable_planning": False,
                        "enable_reasoning": False,
                        "enable_reflection": self.config.enable_reflection,
                    },
                    "tool_choice": "auto",
                    "context_window_size": context.metrics_collector.get("context_window_size"),
                    "knowledge_bases": self.config.knowledge_bases,
                }
                
                logger.info(f"💾 Saving ASSISTANT message with {len(tool_calls)} tool calls to conversation {context.conversation_id}")
                logger.debug(f"   Message ID: {assistant_message_id}")
                logger.debug(f"   Tool calls: {[tc['function']['name'] for tc in tool_calls]}")
                logger.debug(f"   Content: {content[:100] if content else '(empty)'}...")
                
                await ConversationService.add_assistant_message(
                    conversation_id=context.conversation_id,
                    content=content,  # Initial "thinking" content
                    message_id=assistant_message_id,
                    tool_calls=tool_calls,  # Include tool_calls array
                    llm_params=llm_params_snapshot,
                    metadata={
                        "call_id": context.call_id,
                        "parent_call_id": context.parent_call_id,
                        "has_tool_calls": True,
                        "timestamp": datetime.utcnow().isoformat(),
                    }
                )
                logger.info(f"✅ Successfully saved ASSISTANT message with tool_calls")
            except Exception as e:
                logger.error(f"❌ Failed to save assistant message to database: {e}", exc_info=True)

        tool_names = [tc["function"]["name"] for tc in tool_calls]

        # Use a queue to collect events from all tools
        event_queue = asyncio.Queue()
        tool_results = {}
        completed_tools = set()

        # Track error information for final result
        has_errors = False
        error_details = []

        async def execute_single_tool(tool_call):
            nonlocal has_errors  # Allow modification of outer scope variable
            tool_name = tool_call["function"]["name"]
            tool_call_id = tool_call["id"]
            
            # Parse tool arguments
            import json as json_module
            try:
                tool_args = json_module.loads(tool_call["function"]["arguments"])
            except:
                tool_args = {}
            
            # Start tracking tool execution in database
            if context.conversation_id:
                try:
                    from framework.services.execution_service import ExecutionService
                    from framework.models.enums import ExecutionType
                    
                    # Determine if this is a sub-agent
                    is_sub_agent = tool_name in self._sub_agents
                    exec_type = ExecutionType.SUB_AGENT if is_sub_agent else ExecutionType.TOOL
                    
                    # Capture tool display metadata for UI rendering
                    tool_obj = self.tool_manager.get_tool(tool_name) if not is_sub_agent else self._sub_agents.get(tool_name)
                    display_metadata = None
                    if tool_obj:
                        display_metadata = {
                            "icon": getattr(tool_obj, "icon", None),
                            "icon_color": getattr(tool_obj, "icon_color", None),
                            "animation_type": getattr(tool_obj, "animation_type", None),
                            "content_type": getattr(tool_obj, "inferred_content_type", None),
                            "display_name": getattr(tool_obj, "name", tool_name),
                            "description": getattr(tool_obj, "description", None),
                        }
                    
                    logger.info(f"💾 Starting tool call tracking: {tool_name} (type={exec_type.value}, call_id={tool_call_id})")
                    
                    await ExecutionService.start_execution(
                        call_id=tool_call_id,
                        conversation_id=context.conversation_id,
                        tool_name=tool_name,
                        execution_type=exec_type,
                        input_data=tool_args,
                        message_id=f"msg_asst_{context.call_id}",
                        parent_call_id=context.call_id,
                        root_call_id=context.root_call_id,
                        call_depth=1,
                        display_metadata=display_metadata,
                    )
                    
                    logger.info(f"✅ Tool call tracking started successfully for {tool_name}")
                except Exception as e:
                    logger.error(f"❌ CRITICAL: Failed to start tracking tool execution for {tool_name}: {e}", exc_info=True)
                    logger.error(f"❌ Tool call ID: {tool_call_id}, Conversation ID: {context.conversation_id}")

            # Check if it's a regular tool
            tool = self.tool_manager.get_tool(tool_name)
            if tool is not None:
                try:
                    # Check if this is a sub-agent tool (tool name matches a registered sub-agent)
                    is_sub_agent_tool = tool_name in self._sub_agents

                    if is_sub_agent_tool:
                        # For sub-agent tools, call the wrapper function directly to skip Tool's START/END events
                        # This prevents duplicate containers in the UI (tool wrapper + actual sub-agent)
                        async def execute_sub_agent_tool_with_retry():
                            tool_result = ""
                            tool_had_error = False
                            subagent_end_metrics = None
                            # Track accumulated text content for JSON wrapping
                            accumulated_content = ""
                            first_delta_sent = False

                            # Parse arguments for the sub-agent wrapper function
                            import json

                            args = json.loads(tool_call["function"]["arguments"])

                            # Ensure tool.func is callable
                            if not tool.func or not callable(tool.func):
                                raise ValueError(f"Sub-agent tool {tool_name} has no callable function")

                            # Call the wrapper function directly (bypasses tool.run() START/END events)
                            # Synthesize a START for the sub-agent tool wrapper so UI has a container
                            try:
                                from ..models.executable import EventMetadata

                                # Get the sub-agent's configured icon
                                sub_agent_icon = "cloud"  # Default fallback
                                if hasattr(tool, "_agent_config") and tool._agent_config.get("icon"):
                                    sub_agent_icon = tool._agent_config["icon"]
                                elif hasattr(tool, "icon") and tool.icon:
                                    sub_agent_icon = tool.icon

                                subagent_meta = EventMetadata(
                                    icon=sub_agent_icon,
                                    display_name=tool_name,
                                    description=f"Sub-agent: {tool_name}",
                                    content_type="json",
                                    icon_color=None,
                                    animation_type=None,
                                )
                                if context.verbose:
                                    await event_queue.put(
                                        Event.start(
                                            call_id=tool_call_id,
                                            name=tool_name,
                                            role=ExecutionType.SUB_AGENT,
                                            input=args,
                                            parent_call_id=context.call_id,
                                            root_call_id=context.root_call_id,
                                            metadata=subagent_meta,
                                        )
                                    )
                            except Exception:
                                pass

                            # Track sub-agent inner container and subtree for remapping
                            subagent_inner_call_id = None
                            subtree_call_ids = set()

                            # Call the sub-agent wrapper function
                            async for event in tool.func(
                                **args,
                                parent_call_id=tool_call_id,
                                root_call_id=context.root_call_id,
                                verbose=context.verbose,
                                conversation_id=context.conversation_id,
                                message_id=context.message_id,
                            ):
                                # Handle events from the wrapper function
                                if isinstance(event, Event):
                                    # 0) Forward approval events even when verbose is False
                                    if event.type in (
                                        EventType.APPROVAL_REQUIRED,
                                        EventType.APPROVAL_PENDING,
                                        EventType.APPROVAL_APPROVED,
                                        EventType.APPROVAL_DENIED,
                                        EventType.APPROVAL_TIMEOUT,
                                        EventType.APPROVAL_BYPASSED,
                                        EventType.APPROVAL_ESCALATED,
                                    ):
                                        try:
                                            # Determine re-parenting target
                                            if context.verbose:
                                                # Show under wrapper container
                                                await event_queue.put(
                                                    Event(
                                                        type=event.type,
                                                        call_id=tool_call_id,
                                                        parent_call_id=context.call_id,
                                                        root_call_id=context.root_call_id,
                                                        content=event.content,
                                                        metadata=event.metadata or context.metadata,
                                                    )
                                                )
                                            else:
                                                # Hide tool container; show approval on parent agent container
                                                await event_queue.put(
                                                    Event(
                                                        type=event.type,
                                                        call_id=context.call_id,
                                                        parent_call_id=context.parent_call_id,
                                                        root_call_id=context.root_call_id,
                                                        content=event.content,
                                                        metadata=event.metadata or context.metadata,
                                                    )
                                                )
                                        except Exception:
                                            pass
                                        continue
                                    # 1) Intercept START events
                                    if event.type == EventType.START:
                                        # Detect the inner sub-agent START by role and parent linkage to the wrapper
                                        try:
                                            inner_role = None
                                            if isinstance(event.content, dict):
                                                inner_role = event.content.get("role")
                                            if (inner_role == "sub_agent") and (event.parent_call_id == tool_call_id):
                                                subagent_inner_call_id = event.call_id
                                                subtree_call_ids.add(event.call_id)
                                                # Don't forward the inner sub-agent START, but capture its call_id
                                                continue
                                        except Exception:
                                            pass
                                        # Re-parent nested tool STARTs under the wrapper when they belong to the sub-agent subtree
                                        if event.parent_call_id and (
                                            event.parent_call_id == subagent_inner_call_id
                                            or event.parent_call_id in subtree_call_ids
                                        ):
                                            subtree_call_ids.add(event.call_id)
                                            if context.verbose:
                                                await event_queue.put(
                                                    Event.start(
                                                        call_id=event.call_id,
                                                        name=(event.content or {}).get("name", tool_name),
                                                        role=(event.content or {}).get("role", ExecutionType.TOOL),
                                                        input=(event.content or {}).get("input"),
                                                        parent_call_id=tool_call_id,
                                                        root_call_id=context.root_call_id,
                                                        metadata=event.metadata or context.metadata,
                                                    )
                                                )
                                            continue
                                        # Forward other STARTs as-is
                                        if context.verbose:
                                            await event_queue.put(event)
                                        continue

                                    # 2) Intercept DELTA events - accumulate sub-agent text but do not inject wrapper-level JSON deltas
                                    if event.type == EventType.DELTA:
                                        # Accumulate inner sub-agent text deltas and re-emit on wrapper for visibility
                                        if event.call_id and (event.call_id == subagent_inner_call_id):
                                            if isinstance(event.content, str):
                                                accumulated_content += event.content
                                            # Re-emit DELTAs on the wrapper call when verbose to show sub-agent thinking
                                            if context.verbose:
                                                try:
                                                    from ..models.executable import (
                                                        EventMetadata,
                                                    )

                                                    wrapper_delta_meta = EventMetadata(
                                                        icon="cloud",
                                                        display_name=tool_name,
                                                        description=f"Sub-agent: {tool_name}",
                                                        content_type=(
                                                            "text" if isinstance(event.content, str) else "json"
                                                        ),
                                                        icon_color=None,
                                                        animation_type=None,
                                                    )
                                                    await event_queue.put(
                                                        Event.delta(
                                                            call_id=tool_call_id,
                                                            content=event.content,
                                                            parent_call_id=context.call_id,
                                                            root_call_id=context.root_call_id,
                                                            metadata=wrapper_delta_meta,
                                                        )
                                                    )
                                                except Exception:
                                                    pass
                                            # Do not forward the inner sub-agent delta as-is
                                            continue
                                        # Forward other deltas (e.g., nested tool outputs)
                                        if context.verbose:
                                            await event_queue.put(event)
                                        else:
                                            # When verbose is False, surface structured JSON deltas on the parent container
                                            if isinstance(event.content, (dict, list)):
                                                try:
                                                    await event_queue.put(
                                                        Event.delta(
                                                            call_id=context.call_id,
                                                            content=event.content,
                                                            parent_call_id=context.parent_call_id,
                                                            root_call_id=context.root_call_id,
                                                            metadata=event.metadata or context.metadata,
                                                        )
                                                    )
                                                except Exception:
                                                    pass
                                        continue

                                    # 3) Intercept END events
                                    if event.type == EventType.END and isinstance(event.content, dict):
                                        # Inner sub-agent END: capture metrics and final result
                                        if subagent_inner_call_id and event.call_id == subagent_inner_call_id:
                                            final_result = event.content.get("result", "")
                                            if final_result:
                                                tool_result = final_result
                                            subagent_end_metrics = event.content
                                            continue
                                        # Forward other ENDs as-is (only when verbose)
                                        if context.verbose:
                                            await event_queue.put(event)
                                        continue

                                    # 4) Intercept ERROR events
                                    if event.type == EventType.ERROR:
                                        # Error from inner sub-agent → attach to wrapper
                                        if subagent_inner_call_id and event.call_id == subagent_inner_call_id:
                                            tool_had_error = True
                                            tool_result = (
                                                f"Sub-agent tool {tool_name} failed with error (see event stream)"
                                            )
                                            has_errors = True
                                            error_details.append(
                                                {
                                                    "tool_name": tool_name,
                                                    "error_message": (
                                                        event.content.get(
                                                            "error_message",
                                                            "Unknown error",
                                                        )
                                                        if isinstance(event.content, dict)
                                                        else str(event.content)
                                                    ),
                                                    "error_type": (
                                                        event.content.get(
                                                            "error_type",
                                                            "SubAgentToolError",
                                                        )
                                                        if isinstance(event.content, dict)
                                                        else "SubAgentToolError"
                                                    ),
                                                }
                                            )
                                            if context.verbose:
                                                await event_queue.put(
                                                    Event.error(
                                                        call_id=tool_call_id,
                                                        error_message=(
                                                            event.content.get(
                                                                "error_message",
                                                                "Unknown error",
                                                            )
                                                            if isinstance(event.content, dict)
                                                            else str(event.content)
                                                        ),
                                                        error_type=(
                                                            event.content.get(
                                                                "error_type",
                                                                "SubAgentToolError",
                                                            )
                                                            if isinstance(event.content, dict)
                                                            else "SubAgentToolError"
                                                        ),
                                                        parent_call_id=context.call_id,
                                                        root_call_id=context.root_call_id,
                                                        metadata=context.metadata,
                                                    )
                                                )
                                            continue
                                        # Nested errors: re-parent under wrapper
                                        if (event.call_id in subtree_call_ids) or (
                                            event.parent_call_id in subtree_call_ids
                                        ):
                                            if context.verbose:
                                                await event_queue.put(
                                                    Event.error(
                                                        call_id=event.call_id,
                                                        error_message=(
                                                            event.content.get(
                                                                "error_message",
                                                                "Unknown error",
                                                            )
                                                            if isinstance(event.content, dict)
                                                            else str(event.content)
                                                        ),
                                                        error_type=(
                                                            event.content.get(
                                                                "error_type",
                                                                "ToolError",
                                                            )
                                                            if isinstance(event.content, dict)
                                                            else "ToolError"
                                                        ),
                                                        parent_call_id=tool_call_id,
                                                        root_call_id=context.root_call_id,
                                                        metadata=event.metadata or context.metadata,
                                                    )
                                                )
                                            continue
                                        # Forward other errors as-is
                                        if context.verbose:
                                            await event_queue.put(event)
                                        continue

                                else:
                                    # Handle raw result from wrapper (final yield)
                                    if event and str(event).strip():
                                        tool_result = str(event)

                            # Synthesize a wrapper END for the sub-agent wrapper (always when verbose), use metrics if available
                            try:
                                metrics = None
                                if subagent_end_metrics and isinstance(subagent_end_metrics, dict):
                                    from ..models.executable import ExecutionMetrics

                                    metrics = ExecutionMetrics(
                                        total_tokens=subagent_end_metrics.get("total_tokens"),
                                        input_tokens=subagent_end_metrics.get("input_tokens"),
                                        output_tokens=subagent_end_metrics.get("output_tokens"),
                                        total_cost=subagent_end_metrics.get("total_cost"),
                                        llm_calls=subagent_end_metrics.get("llm_calls"),
                                        models_used=subagent_end_metrics.get("models_used"),
                                        context_window_size=subagent_end_metrics.get("context_window_size"),
                                        context_usage_percentage=subagent_end_metrics.get("context_usage_percentage"),
                                        custom_metrics=subagent_end_metrics.get("custom_metrics") or {},
                                    )
                                from ..models.executable import EventMetadata

                                wrapper_end_meta = EventMetadata(
                                    icon="cloud",
                                    display_name=tool_name,
                                    description=f"Sub-agent: {tool_name}",
                                    content_type="json",
                                    icon_color=None,
                                    animation_type=None,
                                )
                                if context.verbose:
                                    await event_queue.put(
                                        Event.end(
                                            call_id=tool_call_id,
                                            result=accumulated_content or tool_result,
                                            metrics=metrics,
                                            parent_call_id=context.call_id,
                                            root_call_id=context.root_call_id,
                                            metadata=wrapper_end_meta,
                                        )
                                    )
                            except Exception:
                                pass

                            return tool_result, tool_had_error

                        # Execute with retry and timeout
                        tool_result, tool_had_error = await asyncio.wait_for(
                            RetryManager.execute_with_retry(
                                execute_sub_agent_tool_with_retry,
                                self.tool_retry_config,
                            ),
                            timeout=self._tool_timeout,
                        )

                        tool_results[tool_call_id] = {
                            "tool_name": tool_name,
                            "result": tool_result,
                            "success": not tool_had_error,
                        }

                    else:
                        # Regular tool execution (existing logic)
                        async def execute_tool_with_retry():
                            tool_result = ""
                            tool_had_error = False
                            async for event in tool.run(
                                input=tool_call["function"]["arguments"],
                                call_id=tool_call_id,  # Use OpenAI's call ID directly
                                parent_call_id=context.call_id,
                                root_call_id=context.root_call_id,
                                stream=context.stream,
                                conversation_id=context.conversation_id,
                                message_id=context.message_id,
                                verbose=context.verbose,  # Use same verbose setting as sub-agents
                                # Pass LLM overrides for sub-agent tools
                                model_override=model_override,
                                temperature_override=temperature_override,
                            ):
                                # Put event in queue for streaming to client
                                await event_queue.put(event)

                                # Collect final result from END event (respects Executable pattern)
                                if event.type == EventType.END and isinstance(event.content, dict):
                                    final_result = event.content.get("result", "")
                                    if final_result:
                                        tool_result = str(final_result)
                                elif event.type == EventType.ERROR:
                                    tool_had_error = True
                                    tool_result = f"Tool {tool_name} failed with error (see event stream)"
                                    # Track error for parent agent
                                    has_errors = True
                                    error_details.append(
                                        {
                                            "tool_name": tool_name,
                                            "error_message": (
                                                event.content.get("error_message", "Unknown error")
                                                if isinstance(event.content, dict)
                                                else str(event.content)
                                            ),
                                            "error_type": (
                                                event.content.get("error_type", "ToolError")
                                                if isinstance(event.content, dict)
                                                else "ToolError"
                                            ),
                                        }
                                    )

                            return tool_result, tool_had_error

                        # Execute with retry and timeout
                        tool_result, tool_had_error = await asyncio.wait_for(
                            RetryManager.execute_with_retry(execute_tool_with_retry, self.tool_retry_config),
                            timeout=self._tool_timeout,
                        )

                        tool_results[tool_call_id] = {
                            "tool_name": tool_name,
                            "result": tool_result,
                            "success": not tool_had_error,
                        }

                except Exception as e:
                    has_errors = True
                    error_msg = f"Tool '{tool_name}' execution failed: {str(e)}"
                    error_details.append(
                        {
                            "tool_name": tool_name,
                            "error_message": str(e),
                            "error_type": type(e).__name__,
                        }
                    )
                    tool_results[tool_call_id] = {
                        "tool_name": tool_name,
                        "result": error_msg,
                        "success": False,
                    }
                    # Stream an immediate ERROR event for this tool to ensure the client sees a terminal state
                    try:
                        await event_queue.put(
                            Event.error(
                                call_id=tool_call_id,
                                error_message=error_msg,
                                error_type=type(e).__name__,
                                parent_call_id=context.call_id,
                                root_call_id=context.root_call_id,
                                metadata=context.metadata,
                            )
                        )
                    except Exception:
                        pass

            # Check if it's a sub-agent
            elif tool_name in self._sub_agents:
                try:
                    # Parse arguments and call sub-agent
                    args = json.loads(tool_call["function"]["arguments"])
                    message = args.get("message", "")

                    # Get the sub-agent instance
                    sub_agent = self._sub_agents[tool_name]

                    # Execute sub-agent with timeout and retry
                    async def execute_sub_agent_with_retry():
                        sub_agent_result = ""
                        sub_agent_had_error = False
                        subagent_end_metrics = None
                        async for event in sub_agent.run(
                            input=tool_call["function"][
                                "arguments"
                            ],  # Pass full JSON like tools for consistent start events
                            call_id=tool_call_id,  # Use OpenAI's call ID directly
                            parent_call_id=context.call_id,
                            root_call_id=context.root_call_id,
                            stream=context.stream,
                            verbose=context.verbose,  # Use same verbose setting as parent agent
                            conversation_id=context.conversation_id,
                            message_id=context.message_id,
                            conversation_history=context.conversation_history,
                            # Pass LLM overrides from parent agent
                            model_override=model_override,
                            temperature_override=temperature_override,
                        ):
                            # Put event in queue for streaming to client
                            await event_queue.put(event)

                            # Collect the final response content for conversation history
                            # Handle both string and structured (JSON) content in delta events
                            if event.type == EventType.DELTA and event.content is not None:
                                # For structured data (dict/list), store as the final result
                                if isinstance(event.content, (dict, list)):
                                    sub_agent_result = event.content
                                # For string content, concatenate for text responses
                                elif isinstance(event.content, str) and event.content.strip():
                                    # Only concatenate if we don't already have structured data
                                    if not isinstance(sub_agent_result, (dict, list)):
                                        if isinstance(sub_agent_result, str):
                                            sub_agent_result += event.content
                                        else:
                                            sub_agent_result = event.content
                            elif event.type == EventType.END and isinstance(event.content, dict):
                                # Get the final result from the END event
                                final_result = event.content.get("result", "")
                                if final_result:
                                    # Preserve structured data or use string result
                                    if (
                                        isinstance(final_result, (dict, list))
                                        or isinstance(final_result, str)
                                        and not isinstance(sub_agent_result, (dict, list))
                                    ):
                                        sub_agent_result = final_result
                                subagent_end_metrics = event.content
                            elif event.type == EventType.ERROR:
                                sub_agent_had_error = True
                                sub_agent_result = f"Sub-agent {tool_name} failed with error (see event stream)"
                                # Track error for parent agent
                                has_errors = True
                                error_details.append(
                                    {
                                        "tool_name": tool_name,
                                        "error_message": (
                                            event.content.get("error_message", "Unknown error")
                                            if isinstance(event.content, dict)
                                            else str(event.content)
                                        ),
                                        "error_type": (
                                            event.content.get("error_type", "SubAgentError")
                                            if isinstance(event.content, dict)
                                            else "SubAgentError"
                                        ),
                                    }
                                )
                                # Don't send END event after ERROR - ERROR is the final event
                                subagent_end_metrics = None

                        # Ensure a final END with metrics exists for the wrapper/node
                        # Only send END if we didn't receive an ERROR event
                        if not sub_agent_had_error:
                            try:
                                if subagent_end_metrics and isinstance(subagent_end_metrics, dict):
                                    from ..models.executable import ExecutionMetrics

                                    metrics = ExecutionMetrics(
                                        total_tokens=subagent_end_metrics.get("total_tokens"),
                                        input_tokens=subagent_end_metrics.get("input_tokens"),
                                        output_tokens=subagent_end_metrics.get("output_tokens"),
                                        total_cost=subagent_end_metrics.get("total_cost"),
                                        llm_calls=subagent_end_metrics.get("llm_calls"),
                                        models_used=subagent_end_metrics.get("models_used"),
                                        context_window_size=subagent_end_metrics.get("context_window_size"),
                                        context_usage_percentage=subagent_end_metrics.get("context_usage_percentage"),
                                        custom_metrics=subagent_end_metrics.get("custom_metrics") or {},
                                    )
                                    await event_queue.put(
                                        Event.end(
                                            call_id=tool_call_id,
                                            result=sub_agent_result,
                                            metrics=metrics,
                                            parent_call_id=context.call_id,
                                            root_call_id=context.root_call_id,
                                            metadata=context.metadata,
                                        )
                                    )
                            except Exception:
                                pass

                        return sub_agent_result, sub_agent_had_error

                    # Execute with retry and timeout
                    sub_agent_result, sub_agent_had_error = await asyncio.wait_for(
                        RetryManager.execute_with_retry(
                            execute_sub_agent_with_retry,
                            self.tool_retry_config,  # Use same config as tools
                        ),
                        timeout=self._tool_timeout,
                    )

                    tool_results[tool_call_id] = {
                        "tool_name": tool_name,
                        "result": sub_agent_result,
                        "success": not sub_agent_had_error,
                    }

                except Exception as e:
                    has_errors = True
                    error_msg = f"Sub-agent '{tool_name}' execution failed: {str(e)}"
                    error_details.append(
                        {
                            "tool_name": tool_name,
                            "error_message": str(e),
                            "error_type": type(e).__name__,
                        }
                    )
                    tool_results[tool_call_id] = {
                        "tool_name": tool_name,
                        "result": error_msg,
                        "success": False,
                    }
                    # Stream an immediate ERROR event for the sub-agent wrapper
                    try:
                        await event_queue.put(
                            Event.error(
                                call_id=tool_call_id,
                                error_message=error_msg,
                                error_type=type(e).__name__,
                                parent_call_id=context.call_id,
                                root_call_id=context.root_call_id,
                                metadata=context.metadata,
                            )
                        )
                    except Exception:
                        pass

            else:
                # Unknown tool
                has_errors = True
                error_msg = f"Unknown tool or sub-agent: {tool_name}"
                error_details.append(
                    {
                        "tool_name": tool_name,
                        "error_message": error_msg,
                        "error_type": "UnknownToolError",
                    }
                )
                tool_results[tool_call_id] = {
                    "tool_name": tool_name,
                    "result": error_msg,
                    "success": False,
                }
            
            # Complete tool execution tracking in database
            if context.conversation_id:
                try:
                    from framework.services.execution_service import ExecutionService
                    
                    tool_result_data = tool_results.get(tool_call_id, {})
                    result = tool_result_data.get("result")
                    
                    # Ensure output_data is always a dict (JSON column requirement)
                    if isinstance(result, dict):
                        output_data = result
                    elif isinstance(result, str):
                        output_data = {"result": result, "type": "string"}
                    elif result is not None:
                        output_data = {"result": str(result), "type": "other"}
                    else:
                        output_data = None
                    
                    await ExecutionService.complete_execution(
                        call_id=tool_call_id,
                        output_data=output_data,
                        error_info={"error": str(result)} if not tool_result_data.get("success") else None,
                        status="completed" if tool_result_data.get("success") else "failed",
                    )
                    
                    logger.info(f"✅ Tool call {tool_call_id} completed tracking saved")
                except Exception as e:
                    logger.error(f"❌ Failed to complete tracking tool execution {tool_call_id}: {e}", exc_info=True)

            # Mark tool as completed
            completed_tools.add(tool_call_id)
            if len(completed_tools) == len(tool_calls):
                # All tools completed, signal end
                await event_queue.put(None)

        # Start all tool executions concurrently
        for tool_call in tool_calls:
            asyncio.create_task(execute_single_tool(tool_call))

        # Stream events as they arrive from tools
        while True:
            event = await event_queue.get()
            if event is None:
                break
            yield event

        # Process results and add to conversation history
        for tool_call in tool_calls:
            tool_call_id = tool_call["id"]
            result = tool_results.get(tool_call_id)
            if result:
                # Use the same serialization utility as regular tools
                content_for_history = serialize_tool_result(result["result"], result["tool_name"])

                # Add tool result to conversation history
                context.conversation_history.append(
                    {
                        "role": MessageRole.TOOL,
                        "tool_call_id": tool_call_id,
                        "name": result["tool_name"],
                        "content": content_for_history,
                    }
                )
                
                # Save tool result message to database
                if context.conversation_id:
                    try:
                        from framework.services.conversation_service import ConversationService
                        from datetime import datetime
                        
                        logger.info(f"💾 Saving TOOL result message for {result['tool_name']} to conversation {context.conversation_id}")
                        logger.debug(f"   Message ID: msg_tool_{tool_call_id}")
                        logger.debug(f"   Tool call ID: {tool_call_id}")
                        logger.debug(f"   Content length: {len(content_for_history)} chars")
                        
                        await ConversationService.add_tool_message(
                            conversation_id=context.conversation_id,
                            content=content_for_history,
                            tool_call_id=tool_call_id,
                            message_id=f"msg_tool_{tool_call_id}",
                            parent_call_id=context.call_id,
                            call_depth=1,
                            metadata={
                                "tool_name": result["tool_name"],
                                "timestamp": datetime.utcnow().isoformat(),
                            }
                        )
                        logger.info(f"✅ Successfully saved TOOL result message")
                    except Exception as e:
                        logger.error(f"❌ Failed to save tool result message to database: {e}", exc_info=True)

        # Store error information in context for final result
        if has_errors:
            # Simple approach: Emit an ERROR event for the parent container
            # This will automatically trigger the frontend error badge system
            error_summary = f"{len(error_details)} tool(s) failed"
            yield Event.error(
                call_id=context.call_id,
                error_message=error_summary,
                error_type="NestedToolError",
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
            )

        # Use sophisticated memory management instead of simple slicing
        context.conversation_history = self.memory_manager.manage_conversation_history(context.conversation_history)

    async def _do(
        self,
        input: str,
        context: ExecutionContext,
        max_turns: int | None = None,
        model_override: str | None = None,
        temperature_override: float | None = None,
        max_tokens_override: int | None = None,
        top_p_override: float | None = None,
        frequency_penalty_override: float | None = None,
        presence_penalty_override: float | None = None,
        reasoning_effort: str | None = None,
        enable_retrieval: bool | None = None,
        enable_planning: bool | None = None,
        enable_reflection: bool | None = None,
        selected_tools: list[str] | None = None,
        **kwargs,
    ) -> AsyncIterator[Event]:
        """
        Main agent logic - orchestrates conversation with LLM and tool execution.

        This method serves as the conductor, coordinating between:
        - LLM conversation (chat)
        - Tool execution (_execute_tool_calls)
        - Sub-agent calls (call_sub_agent)
        - Conversation history management

        Args:
            input: The user input to process
            context: Execution context with call IDs and settings
            max_turns: Maximum conversation turns (uses DEFAULT_MAX_TURNS if not provided)
            model_override: Override LLM model for this conversation
            temperature_override: Override LLM temperature for this conversation
            enable_retrieval: Override retrieval capability for this execution
            enable_planning: Override planning capability for this execution
            enable_reflection: Override reflection capability for this execution
            **kwargs: Additional arguments

        Yields:
            Event.delta(...) for progress updates and results
        """
        # Ensure agent is fully initialized
        self._ensure_initialized()

        # Ensure LLM service is available (auto-initialize if needed)
        try:
            _ = self.llm_service  # This will auto-initialize if needed
        except Exception as e:
            yield Event.error(
                call_id=context.call_id,
                error_message=f"LLM service not available for agent '{self.name}': {str(e)}. "
                "Cannot process conversations. Ensure services are initialized.",
                error_type="ServiceUnavailableError",
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
            )
            return

        # Add user message to conversation history if not already present
        # (Vision content may have already been added as a multimodal user message)
        if not context.conversation_history or context.conversation_history[-1].get("role") != MessageRole.USER:
            context.conversation_history.append({"role": MessageRole.USER, "content": input})
        
        # Save user message to database if conversation tracking is enabled
        if context.conversation_id and context.message_id:
            try:
                from framework.services.conversation_service import ConversationService
                from datetime import datetime
                
                logger.info(f"💾 Saving USER message to conversation {context.conversation_id}")
                logger.debug(f"   Message ID: {context.message_id}")
                logger.debug(f"   Content: {input[:100]}..." if len(input) > 100 else f"   Content: {input}")
                
                await ConversationService.add_user_message(
                    conversation_id=context.conversation_id,
                    content=input,
                    message_id=context.message_id,
                    metadata={
                        "call_id": context.call_id,
                        "timestamp": datetime.utcnow().isoformat(),
                    }
                )
                logger.info(f"✅ Successfully saved USER message")
            except Exception as e:
                # Log error but don't fail execution
                logger.error(f"❌ Failed to save user message to database: {e}", exc_info=True)

        # Apply conversation memory management using cached instance
        context.conversation_history = self.memory_manager.manage_conversation_history(context.conversation_history)

        # Configuration
        max_turns = max_turns or self.config.max_turns
        turn = 0
        max_reflection_attempts = self.config.max_reflection_attempts or DEFAULT_MAX_REFLECTION_ATTEMPTS
        reflection_attempts = 0

        # =================================================================
        # CAPABILITY OVERRIDE RESOLUTION
        # =================================================================
        # The capability flags control AUTOMATIC EXECUTION at specific phases:
        # - retrieval & planning: PRE-CONVERSATION (before main chat loop)
        # - reasoning: POST-TOOL (after non-capability tool calls during conversation)
        # - reflection: POST-RESPONSE (after LLM generates response)
        #
        # Capability tools are always registered and available for LLM function calling.

        def get_effective_capability(capability_name: str, override_value: bool | None) -> bool:
            """
            Resolve effective capability setting for this execution.

            Args:
                capability_name: Name of capability (e.g., 'retrieval', 'planning')
                override_value: Optional override from request (e.g., enable_retrieval=True)

            Returns:
                True if capability should run automatically at its designated phase

            Priority order:
            1. Request override (enable_retrieval=True/False in API call)
            2. Agent's default configuration (enable_retrieval in agent config)
            3. Global default (False)
            """
            if override_value is not None:
                return override_value
            return getattr(self.config, f"enable_{capability_name}", False)

        # More pythonic: resolve all capabilities in one dict comprehension
        capability_overrides = {
            "retrieval": enable_retrieval,
            "planning": enable_planning,
            "reflection": enable_reflection,
        }

        effective_capabilities = {
            capability: get_effective_capability(capability, override)
            for capability, override in capability_overrides.items()
        }

        # Capability tools that should be prevented from creating reasoning loops
        CAPABILITY_TOOLS = {"retrieval", "planning", "reflection"}

        # =================================================================
        # AUTOMATIC CAPABILITY EXECUTION PHASES
        # =================================================================
        # Capabilities run automatically at specific phases IF their effective flag is True:
        # - PRE-CONVERSATION: retrieval & planning (before main conversation loop)
        # - POST-TOOL: reasoning (after non-capability tool calls during conversation)
        # - POST-RESPONSE: reflection (after LLM generates response)
        #
        # The LLM can also call these tools during conversation regardless of these flags.

        # Execute automatic retrieval if enabled
        if effective_capabilities["retrieval"]:
            # Use the new developer API method with effective retrieval setting
            async for event in self.retrieve(
                input,
                context.conversation_history[-10:],
                verbose=context.verbose,
                parent_call_id=context.call_id,
                root_call_id=context.root_call_id,
                conversation_id=context.conversation_id,
                message_id=context.message_id,
            ):
                yield event

        # Execute planning if enabled
        if effective_capabilities["planning"]:
            # Use the new developer API method with effective planning setting
            planning_result = None
            planning_call_id = None
            async for event in self.plan(
                input,
                context.conversation_history[-10:],
                verbose=context.verbose,
                parent_call_id=context.call_id,
                root_call_id=context.root_call_id,
                conversation_id=context.conversation_id,
                message_id=context.message_id,
                model_override=model_override,
                temperature_override=temperature_override,
            ):
                yield event
                # Capture planning call_id for result checking
                if event.type == EventType.START and event.content.get("name") == "planning":
                    planning_call_id = event.call_id
                # Capture planning result from END event, which is now standardized
                if (
                    event.type == EventType.END
                    and planning_call_id
                    and event.call_id == planning_call_id
                    and event.content
                    and isinstance(event.content.get("result"), dict)
                ):
                    planning_result = event.content["result"]

            # Check for early termination from planning
            if planning_result and not planning_result.get("steps") and planning_result.get("final_answer"):
                # This is a direct answer - return it immediately
                yield Event.delta(
                    call_id=context.call_id,
                    content=planning_result["final_answer"],
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    metadata=context.metadata,
                )
                return

        # 2. MAIN CONVERSATION LOOP
        while turn < max_turns:
            turn += 1

            # Stream LLM response and collect final result
            content_buffer = ""
            tool_calls = []
            # Capture prompt builder metadata for sidebar (blocks + estimated tokens)
            blocks_used = None
            estimated_tokens = None

            async for event in self.chat(
                messages=context.conversation_history.copy(),
                context=context,
                model_override=model_override,
                temperature_override=temperature_override,
                effective_capabilities=effective_capabilities,
                max_tokens_override=max_tokens_override,
                top_p_override=top_p_override,
                frequency_penalty_override=frequency_penalty_override,
                presence_penalty_override=presence_penalty_override,
                reasoning_effort=reasoning_effort,
                selected_tools=selected_tools,
            ):
                if event.type == EventType.DELTA:
                    # Check if it's the final response with tool calls
                    if isinstance(event.content, dict) and "tool_calls" in event.content:
                        # This is the final response from chat - extract data but don't yield
                        content_buffer = event.content.get("final_response", "")
                        tool_calls = event.content.get("tool_calls", [])
                        # Prompt builder details available via dedicated API endpoint for performance:
                        # UI can call POST /prompts/{agent_id}/preview when sidebar is opened
                        break
                    elif isinstance(event.content, str):
                        # Regular streaming content - pass through and accumulate
                        content_buffer += event.content
                        yield event  # Stream individual chunks

                elif event.type == EventType.ERROR:
                    # Propagate error by raising an exception
                    error_content = event.content or {}
                    error_message = error_content.get("error_message", "Unknown error from chat")
                    error_type = error_content.get("error_type", "ChatError")
                    raise RuntimeError(f"{error_type}: {error_message}")

            # Decide what to do based on LLM response
            if tool_calls:
                # LLM wants to use tools - execute them with unified handling
                async for tool_event in self._execute_tool_calls(
                    tool_calls,
                    context,
                    content_buffer,
                    model_override,
                    temperature_override,
                    max_tokens_override,
                    top_p_override,
                    frequency_penalty_override,
                    presence_penalty_override,
                    reasoning_effort,
                    effective_capabilities,
                ):
                    yield tool_event


                # Continue conversation loop with tool results
                continue

            elif content_buffer:
                # LLM provided final response (no tool calls this time)
                context.conversation_history.append({"role": MessageRole.ASSISTANT, "content": content_buffer})
                
                # Save final assistant message to database
                if context.conversation_id:
                    try:
                        from framework.services.conversation_service import ConversationService
                        from datetime import datetime
                        
                        # Build LLM params snapshot for final response
                        llm_params_snapshot = {
                            "model": model_override or self.config.llm_config.get("model", "unknown"),
                            "temperature": temperature_override or self.config.llm_config.get("temperature", 0.7),
                            "max_tokens": max_tokens_override or self.config.max_tokens,
                            "top_p": top_p_override or self.config.top_p,
                            "frequency_penalty": frequency_penalty_override or self.config.frequency_penalty,
                            "presence_penalty": presence_penalty_override or self.config.presence_penalty,
                            "reasoning_effort": reasoning_effort or self.config.reasoning_effort,
                            "capabilities": effective_capabilities or {
                                "enable_retrieval": self.config.enable_retrieval,
                                "enable_planning": False,
                                "enable_reasoning": False,
                                "enable_reflection": self.config.enable_reflection,
                            },
                            "tool_choice": "none",  # Final response has no tool calls
                            "context_window_size": context.metrics_collector.get("context_window_size"),
                            "knowledge_bases": self.config.knowledge_bases,
                        }
                        
                        logger.info(f"💾 Saving FINAL ASSISTANT message (turn {turn}) to conversation {context.conversation_id}")
                        logger.debug(f"   Message ID: msg_final_{context.call_id}_{turn}")
                        logger.debug(f"   Content: {content_buffer[:100]}..." if len(content_buffer) > 100 else f"   Content: {content_buffer}")
                        logger.debug(f"   Has tool_calls: False (final response)")
                        
                        await ConversationService.add_assistant_message(
                            conversation_id=context.conversation_id,
                            content=content_buffer,
                            message_id=f"msg_final_{context.call_id}_{turn}",
                            tool_calls=None,
                            llm_params=llm_params_snapshot,
                            metadata={
                                "call_id": context.call_id,
                                "turn": turn,
                                "is_final_response": True,
                                "timestamp": datetime.utcnow().isoformat(),
                            }
                        )
                        logger.info(f"✅ Successfully saved FINAL ASSISTANT message")
                    except Exception as e:
                        logger.error(f"❌ Failed to save final assistant message to database: {e}", exc_info=True)

                # 4. POST-RESPONSE REFLECTION
                reflection_result = None  # Initialize to None to prevent UnboundLocalError
                if effective_capabilities["reflection"] and reflection_attempts < max_reflection_attempts:
                    reflection_attempts += 1

                    # Use the API method with effective reflection setting
                    reflection_call_id = None
                    async for event in self.reflect(
                        content_buffer,
                        input,
                        context.conversation_history[-10:],
                        verbose=context.verbose,
                        parent_call_id=context.call_id,
                        root_call_id=context.root_call_id,
                        conversation_id=context.conversation_id,
                        message_id=context.message_id,
                        model_override=model_override,
                        temperature_override=temperature_override,
                    ):
                        yield event  # Always return reflection response to client
                        # Capture reflection call_id for result checking
                        if event.type == EventType.START and event.content.get("name") == "reflection":
                            reflection_call_id = event.call_id
                        # Capture reflection result from END event, which is now standardized
                        if (
                            event.type == EventType.END
                            and reflection_call_id
                            and event.call_id == reflection_call_id
                            and event.content
                            and isinstance(event.content.get("result"), dict)
                        ):
                            reflection_result = event.content["result"]

                    # Check if response is inadequate and needs refinement
                    if reflection_result and not reflection_result.get("adequate", True):
                        # Response is inadequate, add critique for next turn
                        critique = reflection_result.get("critique", "")
                        if critique:
                            # Use proper refinement prompt from config
                            from framework.prompts.system_prompts import (
                                DEFAULT_REFINEMENT_PROMPT,
                            )

                            refinement_message = DEFAULT_REFINEMENT_PROMPT.format(critique=critique)
                            context.conversation_history.append(
                                {
                                    "role": MessageRole.SYSTEM,
                                    "content": refinement_message,
                                }
                            )
                        continue  # Another turn

                # Response is adequate or max reflection attempts reached
                # Add reflection metadata to final response for frontend display
                if reflection_result:
                    if not hasattr(context.metadata, "additional_data"):
                        context.metadata.additional_data = {}
                    context.metadata.additional_data["reflection_adequate"] = reflection_result.get("adequate", True)
                    if not reflection_result.get("adequate", True):
                        context.metadata.additional_data["reflection_reason"] = reflection_result.get("critique", "")
                break

            else:
                # No content or tool calls - this can happen in test environments
                # Return a minimal response instead of failing
                context.conversation_history.append(
                    {
                        "role": MessageRole.ASSISTANT,
                        "content": "I apologize, but I didn't receive a proper response from the LLM. Please try again.",
                    }
                )
                break

        # Check termination conditions
        if turn >= max_turns:
            raise ValueError(f"Maximum conversation turns ({max_turns}) reached")
        
        # Save execution metrics to database at end of agent execution
        if context.conversation_id:
            try:
                from framework.services.execution_service import ExecutionService
                from framework.models.enums import ExecutionType
                from framework.models.executable import ExecutionMetrics
                import time
                
                logger.info(f"💾 Saving execution metrics for conversation {context.conversation_id}")
                
                # Calculate execution duration (approximate - would need start_time tracked)
                duration_ms = context.metrics_collector.get("duration_ms", 0)
                
                # Build ExecutionMetrics from context
                metrics = ExecutionMetrics(
                    duration=duration_ms / 1000.0 if duration_ms else None,
                    success=True,
                    total_tokens=context.metrics_collector["total_tokens"],
                    input_tokens=context.metrics_collector["input_tokens"],
                    output_tokens=context.metrics_collector["output_tokens"],
                    total_cost=context.metrics_collector["total_cost"],
                    llm_calls=context.metrics_collector["llm_calls"],
                    models_used=list(context.metrics_collector["models_used"]),
                    context_window_size=context.metrics_collector["context_window_size"],
                    context_usage_percentage=context.metrics_collector["context_usage_percentage"],
                    custom_metrics=context.get_custom_metrics(),
                )
                
                logger.info(f"📊 Metrics to save: {metrics.total_tokens} tokens, ${metrics.total_cost:.4f}")
                
                await ExecutionService.log_execution_metrics(
                    call_id=context.call_id,
                    conversation_id=context.conversation_id,
                    execution_type=ExecutionType.AGENT,
                    metrics=metrics,
                )
                
                logger.info(f"✅ Execution metrics saved successfully")
            except Exception as e:
                # Log error but don't fail execution
                logger.error(f"❌ Failed to save execution metrics to database: {e}", exc_info=True)

    def to_dict(self) -> dict[str, Any]:
        """
        Convert agent to dictionary with full metadata.

        Returns:
            Dictionary with agent information including capabilities and statistics
        """
        base_dict = super().to_dict()

        # Get counts using safe methods
        tool_count = len(self.list_tools())
        sub_agent_count = len(self.list_sub_agents())
        kb_count = len(self.list_knowledge_bases())

        # Get capabilities using safe method
        capabilities = self.get_capabilities()

        return {
            **base_dict,
            "tool_count": tool_count,
            "sub_agent_count": sub_agent_count,
            "knowledge_base_count": kb_count,
            "capabilities": capabilities,
            "llm_config": getattr(self, "_config_overrides", {}).get("llm_config", {}),
            "system_prompt": self.system_prompt,
        }
