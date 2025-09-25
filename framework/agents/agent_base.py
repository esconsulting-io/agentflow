"""
Agent Base Module - Core Agent Interface

This module provides the foundational AgentBase class that contains the core
agent interface, initialization, and basic properties. All other agent functionality
is built upon this base through a mixin pattern.

Key Responsibilities:
- Agent initialization and configuration
- Basic properties (name, identifier, config)
- Lazy loading of services (LLM, tool manager, memory manager)
- Helper methods for configuration resolution and validation
- Base lifecycle management
"""

from functools import cached_property
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from framework.agents.conversation_memory import ConversationMemoryManager
    from framework.llm.llm_service import LLMService

from config.settings import (
    DEFAULT_AGENT_LLM_CONFIG,
    DEFAULT_ENABLE_PLANNING,
    DEFAULT_ENABLE_REASONING,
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
from framework.llm.retry_manager import RetryManager
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AgentConfig
from framework.models.enums import ExecutionType
from framework.models.executable import Executable
from framework.services import ServiceRegistry
from framework.tools.tool_manager import ToolManager

logger = get_logger()


class AgentBase(Executable):
    """
    Base Agent class providing core agent interface and initialization.

    This class handles:
    - Agent configuration and initialization
    - Lazy loading of core services (LLM, tool manager, memory)
    - Basic properties and helper methods
    - Configuration validation and resolution

    Other agent functionality is provided through mixins that inherit from this base.
    """

    def _resolve_decorator_config(
        self, name: str | None, description: str | None, icon: str | None
    ):
        """Helper to resolve configuration from decorator if not provided in constructor."""
        decorator_config = getattr(self.__class__, "_agent_config", {})

        return (
            name if name is not None else decorator_config.get("name"),
            (
                description
                if description is not None
                else decorator_config.get("description")
            ),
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
        system_prompt: str | None = None,
        enable_retrieval: bool = DEFAULT_ENABLE_RETRIEVAL,
        enable_planning: bool = DEFAULT_ENABLE_PLANNING,
        enable_reasoning: bool = DEFAULT_ENABLE_REASONING,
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
            system_prompt: Custom system prompt
            enable_retrieval: Enable retrieval capabilities
            enable_planning: Enable planning capabilities
            enable_reasoning: Enable reasoning capabilities
            enable_reflection: Enable reflection capabilities
            max_turns: Maximum conversation turns before stopping (default from config)
            max_conversation_messages: Maximum total messages before pruning (default: 50)
            target_conversation_messages: Target number of messages after pruning (default: 30)
            preserve_recent_turns: Always preserve this many recent complete turns (default: 10)
            **config_overrides: Additional configuration overrides
        """
        # Resolve configuration from decorator if not provided
        name, description, icon = self._resolve_decorator_config(
            name, description, icon
        )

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
            "system_prompt": system_prompt,
            "enable_retrieval": enable_retrieval,
            "enable_planning": enable_planning,
            "enable_reasoning": enable_reasoning,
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
        self._sub_agents: dict[str, AgentBase] = {}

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
            _ = self.config

            # Auto-register capability tools if enabled
            self._register_capability_tools()

            # Auto-register agent-specific tools
            if hasattr(self, "_register_agent_specific_tools"):
                self._register_agent_specific_tools()

            # LLM service is optional for basic operations - only initialize when needed
            # Mark as initialized
            self._initialized = True

    def _register_capability_tools(self) -> None:
        """
        Register all capability tools for this agent.

        IMPORTANT: Capability tools are ALWAYS registered and available for LLM function calling,
        regardless of the agent's default capability settings (enable_retrieval, enable_planning, etc.).

        The capability flags (enable_*) only control:
        1. Whether capabilities run automatically at their designated phases:
           - retrieval & planning: PRE-CONVERSATION (before main chat loop)
           - reasoning: POST-TOOL (after non-capability tool calls during conversation)
           - reflection: POST-RESPONSE (after LLM generates response)
        2. Whether frontend overrides can enable/disable automatic execution

        The LLM can always call these tools during conversation, regardless of capability settings.
        This design allows maximum flexibility - the LLM can decide when to use capabilities,
        and the frontend can control automatic pre-conversation execution.

        Uses shared tool instances from the global registry to prevent duplication.
        """
        try:
            # Import the global registry
            from framework.registry import global_tool_registry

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
                    logger.debug(
                        f"Could not import capability tools for agent '{self.name}': {e}"
                    )
                    return

            # Register all capability tools with the agent's tool manager
            registered_count = 0
            for tool_name, tool_instance in capability_tools.items():
                try:
                    # Register the shared tool instance
                    self.tool_manager.register_tool(tool_instance)
                    registered_count += 1
                    logger.debug(
                        f"Registered capability tool '{tool_name}' for agent '{self.name}'"
                    )
                except Exception as e:
                    logger.warning(
                        f"Failed to register capability tool '{tool_name}' for agent '{self.name}': {e}"
                    )

            logger.debug(
                f"Registered {registered_count} capability tools for agent '{self.name}'"
            )

        except ImportError as e:
            logger.debug(
                f"Global tool registry not available for agent '{self.name}': {e}"
            )
        except Exception as e:
            logger.warning(
                f"Error registering capability tools for agent '{self.name}': {e}"
            )

    @cached_property
    def config(self) -> AgentConfig:
        """Build configuration from decorator + overrides."""
        decorator_config = getattr(self.__class__, "_agent_config", {})

        # Extract only config-related overrides (not service instances)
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
            "enable_reasoning",
            "enable_retrieval",
            "max_reflection_attempts",
            "knowledge_bases",
            "max_turns",  # Added to support max_turns configuration
        }
        config_overrides = {
            k: v for k, v in self._config_overrides.items() if k in config_keys
        }

        config_data = {
            "name": self.name,
            **decorator_config,  # Start with decorator values
            **config_overrides,  # Override with constructor values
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
            from framework.llm.llm_service import (
                LLMService,  # Lazy import to avoid circular dependency
            )

            return ServiceRegistry.get("llm_service", LLMService)
        except ValueError:
            # Service not found - auto-initialize it
            return self._auto_initialize_llm_service()

    @cached_property
    def memory_manager(self) -> "ConversationMemoryManager":
        """Get conversation memory manager with cached configuration."""
        from framework.agents.conversation_memory import (
            ConversationMemoryManager,
            MemoryConfig,
        )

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
        """Auto-initialize LLM service if not already available."""
        import os

        from openai import AsyncOpenAI

        # Check if API key is available
        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError(
                f"Cannot auto-initialize LLM service for agent '{self.name}': "
                "OpenAI API key not configured. Please set OPENAI_API_KEY in your .env file."
            )

        # Create OpenAI client and service
        from framework.llm.llm_service import OpenAICompletionService

        openai_client = AsyncOpenAI(api_key=api_key)
        llm_service = OpenAICompletionService(client=openai_client)

        # Register it in ServiceRegistry for future use
        ServiceRegistry.register("llm_service", llm_service)

        return llm_service

    def _has_llm_service(self) -> bool:
        """Check if LLM service is available without triggering initialization."""
        if self._llm_service is not None:
            return True
        try:
            from framework.llm.llm_service import (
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
            logger.debug(
                f"Failed to load prompt builder config for agent {self.name}: {e}"
            )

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
            from framework.models.core_models import RetryStrategy

            self._tool_retry_config = RetryManager.configure_retry(
                strategy=RetryStrategy.EXPONENTIAL,
                max_retries=DEFAULT_TOOL_MAX_RETRIES,
                retry_delay=DEFAULT_TOOL_RETRY_DELAY,
                backoff_factor=DEFAULT_TOOL_BACKOFF_FACTOR,
            )
        return self._tool_retry_config

    def to_dict(self) -> dict[str, Any]:
        """
        Convert agent to dictionary with full metadata.

        Returns:
            Dictionary with agent information including capabilities and statistics
        """
        base_dict = super().to_dict()

        # Get counts using safe methods
        tool_count = len(self.list_tools()) if hasattr(self, "list_tools") else 0
        sub_agent_count = (
            len(self.list_sub_agents()) if hasattr(self, "list_sub_agents") else 0
        )
        kb_count = (
            len(self.list_knowledge_bases())
            if hasattr(self, "list_knowledge_bases")
            else 0
        )

        # Get capabilities using safe method
        capabilities = (
            self.get_capabilities() if hasattr(self, "get_capabilities") else {}
        )

        return {
            **base_dict,
            "tool_count": tool_count,
            "sub_agent_count": sub_agent_count,
            "knowledge_base_count": kb_count,
            "capabilities": capabilities,
            "llm_config": getattr(self, "_config_overrides", {}).get("llm_config", {}),
            "system_prompt": self.system_prompt,
        }
