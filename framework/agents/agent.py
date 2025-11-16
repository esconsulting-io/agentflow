"""
Agent base class with tool management, sub-agent support, and LLM integration.

All execution follows the Executable protocol (run() → _do() → events).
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

from ..llm.retry_manager import RetryManager
from ..logging.enhanced_logger import get_logger
from ..models.agent_models import AgentConfig
from ..models.enums import ExecutionType, MessageRole
from ..models.executable import Event, EventType, Executable, ExecutionContext
from ..services import ServiceRegistry
from ..tools.tool import Tool
from ..tools.tool_manager import ToolManager
from ..utils.kwargs_utils import build_call_id, build_llm_overrides_simple
from ..utils.serialization import serialize_tool_result
from ..utils.sse import safe_json_serialize

logger = get_logger()


class Agent(Executable):
    """
    Agent with tool management, sub-agent delegation, and LLM conversation.
    """

    def _resolve_decorator_config(self, name: str | None, description: str | None, icon: str | None):
        """Resolve configuration from decorator if not provided."""
        cfg = getattr(self.__class__, "_agent_config", {})
        return (name or cfg.get("name"), description or cfg.get("description"), icon or cfg.get("icon"))

    def _validate_llm_config(self, llm_config: dict[str, Any]) -> None:
        """Validate required LLM configuration."""
        if "model" not in llm_config or "temperature" not in llm_config:
            raise ValueError(f"Agent '{self.name}' missing required 'model' or 'temperature' in llm_config")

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

        merged_llm_config = DEFAULT_AGENT_LLM_CONFIG.copy()
        if llm_config:
            merged_llm_config.update(llm_config)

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

        self._tool_timeout = getattr(self, "_tool_timeout", DEFAULT_TOOL_TIMEOUT)
        self._llm_timeout = getattr(self, "_llm_timeout", DEFAULT_LLM_TIMEOUT)
        self._tool_retry_config = None
        self._llm_service = llm_service
        self._initialized = False
        self._sub_agents: dict[str, Agent] = {}
        self._db_agent_id: str | None = None
        self._sub_agent_ids: list[str] = []
        self._sub_agents_cache: dict[str, Agent] = {}
        self._registered_knowledge_bases: list[str] = []


    @property
    def role(self) -> ExecutionType:
        """Agents have AGENT role."""
        return ExecutionType.AGENT

    def _ensure_initialized(self) -> None:
        """Ensure agent is fully initialized before use, but don't require LLM service for basic operations."""
        if not self._initialized:
            _ = self.tool_manager
            self._register_capability_tools()
            self._initialized = True

    def _register_capability_tools(self) -> None:
        """
        Register capability tools (retrieval, planning, reflection) if any capability is enabled.
        """
        has_any_capability = any([
            self.config.enable_retrieval,
            self.config.enable_planning,
            self.config.enable_reflection,
        ])
        if not has_any_capability:
            self._register_agent_specific_tools()
            return
        try:
            from ..registry import global_tool_registry

            capability_tools = global_tool_registry.get_capability_tools()

            if not capability_tools:
                try:
                    from tools.internal import (
                        plan_update,
                        planning,
                        reflection,
                        retrieval,
                    )

                    capability_tools = global_tool_registry.get_capability_tools()
                except ImportError:
                    return

            for capability_name, tool in capability_tools.items():
                if not self.tool_manager.has_tool_id(tool.id):
                    self.tool_manager.register_tool(tool)
        except Exception:
            pass
        self._register_agent_specific_tools()

    def _register_agent_specific_tools(self) -> None:
        """
        Register agent-specific tools from global registry.
        """
        try:
            from ..registry import global_tool_registry

            agent_tools = global_tool_registry.get_tools_for_agent(self.name)
            tools_registered = 0
            for tool in agent_tools:
                if not self.tool_manager.has_tool_id(tool.id):
                    self.tool_manager.register_tool(tool)
                    tools_registered += 1
            if tools_registered > 0:
                logger.info(f"Registered {tools_registered} tools for '{self.name}'")
        except Exception:
            pass

    def reload_tools_from_registry(self) -> int:
        """Reload agent-specific tools from global registry. Returns count of new tools."""
        try:
            from ..registry import global_tool_registry
            count = 0
            for tool in global_tool_registry.get_tools_for_agent(self.name):
                if not self.tool_manager.has_tool_id(tool.id):
                    self.tool_manager.register_tool(tool)
                    count += 1
            return count
        except Exception:
            return 0

    @cached_property
    def config(self) -> AgentConfig:
        """Build configuration from decorator + overrides."""
        return AgentConfig(**{
            "name": self.name,
            **getattr(self.__class__, "_agent_config", {}),
            **{k: v for k, v in self._config_overrides.items() if v is not None},
        })

    @cached_property
    def tool_manager(self) -> ToolManager:
        """Get tool manager, creating if needed."""
        return ToolManager(agent_name=self.name)

    @cached_property
    def llm_service(self) -> "LLMService":
        """Get LLM service, lazy-loaded with auto-initialization."""
        if self._llm_service is not None:
            return self._llm_service
        try:
            from ..llm.llm_protocol import (
                LLMService,
            )

            return ServiceRegistry.get("llm_service", LLMService)
        except ValueError:
            return self._auto_initialize_llm_service()

    @cached_property
    def memory_manager(self) -> "ConversationMemoryManager":
        """Get conversation memory manager with cached configuration."""
        from .conversation_memory import ConversationMemoryManager, MemoryConfig

        memory_config = MemoryConfig(
            max_total_messages=getattr(self.config, "max_conversation_messages", 50),
            target_messages=getattr(self.config, "target_conversation_messages", 10),
            preserve_recent_turns=getattr(self.config, "preserve_recent_turns", 5),
            enable_summarization=True,
            summary_max_tokens=10_000,
        )
        return ConversationMemoryManager(memory_config, llm_service=self.llm_service)

    def _auto_initialize_llm_service(self) -> "LLMService":
        """Auto-initialize LiteLLM service. API verified: litellm v1.x"""
        from config.settings import DEFAULT_AGENT_LLM_MODEL
        from ..llm.litellm_service import LiteLLMService

        llm_service = LiteLLMService(default_model=DEFAULT_AGENT_LLM_MODEL)
        ServiceRegistry.register("llm_service", llm_service)
        return llm_service

    @property
    def identifier(self) -> str:
        """Get the unique identifier for this agent from the registry."""
        return getattr(self, "_registry_id", None) or f"agent_{self.name}"

    @cached_property
    def system_prompt(self) -> str:
        """Get the agent system prompt."""
        if self.config.system_prompt:
            return self.config.system_prompt

        try:
            from app.endpoints.prompts import _saved_configurations

            agent_config_key = self.identifier
            if agent_config_key in _saved_configurations:
                config = _saved_configurations[agent_config_key]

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

        except Exception:
            pass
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
        Register a tool for this agent.
        """
        self._ensure_initialized()
        if not hasattr(tool, "name") or not tool.name:
            raise ValueError(f"Tool must have a name: {tool}")
        if not hasattr(tool, "id") or not tool.id:
            raise ValueError(f"Tool must have an ID: {tool}")

        if self.tool_manager.has_tool_id(tool.id):
            raise ValueError(
                f"Duplicate tool ID: Tool with ID '{tool.id}' is already registered for agent '{self.name}'."
            )
        self.tool_manager.register_tool(tool)

    def register_tools(self, tools: list["Tool"]) -> None:
        """Register multiple tools."""
        for tool in tools:
            self.register_tool(tool)

    def register_sub_agent(self, agent: "Agent") -> None:
        """
        Register a sub-agent.
        """
        self._ensure_initialized()
        if not hasattr(agent, "name") or not agent.name:
            raise ValueError(f"Agent must have a name: {agent}")

        if agent.name in self._sub_agents:
            raise ValueError(f"Sub-agent '{agent.name}' is already registered for agent '{self.name}'")

        self._sub_agents[agent.name] = agent

        from ..agents.sub_agent import SubAgent

        if isinstance(agent, SubAgent):
            from ..models.enums import ExecutionType
            from ..tools.tool import Tool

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
                final_result = None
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
                    yield event
                    if (
                        event.type == EventType.END
                        and event.call_id.startswith("sub_agent_")
                        and isinstance(event.content, dict)
                        and "result" in event.content
                    ):
                        final_result = event.content["result"]
                if final_result is not None:
                    yield final_result

            tool_schema = agent.tool_schema
            approval_config = None
            if hasattr(agent.__class__, "_agent_config"):
                approval_config = agent.__class__._agent_config.get("approval_config")

            sub_agent_tool = Tool(
                func=sub_agent_tool_wrapper,
                name=agent.name,
                description=agent.description or f"Sub-agent: {agent.name}",
                callable_type=ExecutionType.SUB_AGENT,
                args_schema=tool_schema,
                icon=getattr(agent, "icon", None),
                sub_agent_instance=agent,
                approval_config=approval_config,
            )
            self.tool_manager.register_tool(sub_agent_tool)

    def register_sub_agents(self, agents: list[Any]) -> None:
        """Register multiple sub-agents."""
        for agent in agents:
            self.register_sub_agent(agent)

    def list_tools(self) -> list[str]:
        """List all registered tool names."""
        try:
            self._ensure_initialized()
            return self.tool_manager.list_tools(format="names")
        except Exception:
            return []

    def list_sub_agents(self) -> list[str]:
        """List all registered sub-agent names."""
        return list(self._sub_agents.keys())

    def get_tools(self) -> list:
        """Return all registered tool objects."""
        return self.tool_manager.list_tools(format="objects")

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

            logger = get_logger()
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
        return tools

    def get_capabilities(self) -> dict[str, bool]:
        """Get agent capabilities."""
        return {
            "retrieval": getattr(self.config, "enable_retrieval", False),
            "planning": getattr(self.config, "enable_planning", False),
            "reflection": getattr(self.config, "enable_reflection", False),
        }

    async def register_knowledge_base(self, knowledge_base) -> None:
        """
        Register a knowledge base.
        """
        from ..knowledge.knowledge_base import KnowledgeBase
        if not isinstance(knowledge_base, KnowledgeBase):
            raise ValueError(f"Expected KnowledgeBase instance, got {type(knowledge_base)}")
        if knowledge_base.name not in self._registered_knowledge_bases:
            self._registered_knowledge_bases.append(knowledge_base.name)

    def list_knowledge_bases(self) -> list[str]:
        """List available knowledge bases."""
        if self._registered_knowledge_bases:
            return self._registered_knowledge_bases.copy()
        try:
            from ..knowledge.knowledge_base import KnowledgeBase
            return [kb.name for kb in KnowledgeBase.list() if hasattr(kb, "name")]
        except (ImportError, Exception):
            return []

    async def plan(self, query: str, conversation_history: list[dict[str, Any]] | None = None,
                   call_id: str | None = None, verbose: bool | None = None, parent_call_id: str | None = None,
                   root_call_id: str | None = None, conversation_id: str | None = None,
                   message_id: str | None = None, model_override: str | None = None,
                   temperature_override: float | None = None) -> AsyncIterator[Event]:
        """Execute planning capability."""
        tool = self.tool_manager.get_tool("planning")
        if tool is None:
            raise ValueError("Planning tool not found")

        arguments = {
            "query": query,
            "conversation_history": conversation_history or [],
            "agent_name": self.name,
        }

        llm_config_override = build_llm_overrides_simple(
            model=model_override,
            temperature=temperature_override,
        )

        async for event in tool.run(
            input=json.dumps(arguments),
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

    async def retrieve(self, query: str, conversation_history: list[dict[str, Any]] | None = None,
                       call_id: str | None = None, verbose: bool | None = None, parent_call_id: str | None = None,
                       root_call_id: str | None = None, conversation_id: str | None = None,
                       message_id: str | None = None) -> AsyncIterator[Event]:
        """Execute retrieval capability."""
        tool = self.tool_manager.get_tool("retrieval")
        if tool is None:
            raise ValueError("Retrieval tool not found")

        arguments = {
            "query": query,
            "conversation_history": conversation_history or [],
            "agent_name": self.name,
        }

        async for event in tool.run(
            input=json.dumps(arguments),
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

    async def reflect(self, response: str, original_query: str, conversation_history: list[dict[str, Any]] | None = None,
                      call_id: str | None = None, verbose: bool | None = None, parent_call_id: str | None = None,
                      root_call_id: str | None = None, conversation_id: str | None = None,
                      message_id: str | None = None, model_override: str | None = None,
                      temperature_override: float | None = None) -> AsyncIterator[Event]:
        """Execute reflection capability."""
        tool = self.tool_manager.get_tool("reflection")
        if tool is None:
            raise ValueError("Reflection tool not found")

        arguments = {
            "response": response,
            "original_query": original_query,
            "conversation_history": conversation_history or [],
            "agent_name": self.name,
        }

        llm_config_override = build_llm_overrides_simple(
            model=model_override,
            temperature=temperature_override,
        )

        async for event in tool.run(
            input=json.dumps(arguments),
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

    async def call_tool(self, tool_or_name: Union[str, "Tool"], arguments: dict[str, Any],
                        context: ExecutionContext | None = None) -> AsyncIterator[Event]:
        """Call a tool and stream its events."""
        self._ensure_initialized()
        if isinstance(tool_or_name, str):
            tool = self.tool_manager.get_tool(tool_or_name)
            if tool is None:
                raise ValueError(f"Tool '{tool_or_name}' not found. Available tools: {self.list_tools()}")
        else:
            tool = tool_or_name
        tool_name = tool.name if isinstance(tool_or_name, str) else tool.name
        if context is None:
            context = ExecutionContext(
                call_id=build_call_id("tool"),
                parent_call_id=None,
                root_call_id=None,
                stream=True,
                verbose=False,
                conversation_id=build_call_id("tool"),
                message_id=build_call_id("tool"),
                conversation_history=[],
            )

        async for event in tool.run(
            input=json.dumps(arguments),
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

    async def call_sub_agent(self, agent_name: str, message: str, context: ExecutionContext,
                             conversation_history: list[dict[str, Any]] | None = None) -> AsyncIterator[Event]:
        """Call a registered sub-agent and stream its events."""
        if agent_name not in self._sub_agents:
            raise ValueError(f"Sub-agent '{agent_name}' not found")
        sub_agent = self._sub_agents[agent_name]
        async for event in sub_agent.run(
            input=message,
            call_id=build_call_id("subagent"),
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            stream=context.stream,
            verbose=context.verbose,
            conversation_id=context.conversation_id,
            message_id=context.message_id,
            conversation_history=conversation_history,
        ):
            yield event

    async def chat(self, messages: list[dict[str, Any]], context: ExecutionContext,
                   model_override: str | None = None, temperature_override: float | None = None,
                   effective_capabilities: dict[str, bool] | None = None, max_tokens_override: int | None = None,
                   top_p_override: float | None = None, frequency_penalty_override: float | None = None,
                   presence_penalty_override: float | None = None, reasoning_effort: str | None = None,
                   selected_tools: list[str] | None = None) -> AsyncIterator[Event]:
        """Chat with LLM and stream response. API verified: openai v1.x"""
        if selected_tools is not None and len(selected_tools) > 0:
            if selected_tools == ["all"] or "all" in selected_tools:
                tools = self.get_tool_definitions
            else:
                normalized_tools = []
                for tool_id in selected_tools:
                    if isinstance(tool_id, str) and "::" in tool_id:
                        normalized_tools.append(tool_id.split("::", 1)[1])
                    else:
                        normalized_tools.append(tool_id)
                tools = self.tool_manager.get_filtered_tool_definitions(tool_filter=normalized_tools)
        elif selected_tools is not None and len(selected_tools) == 0:
            tools = []
        else:
            tools = self.get_tool_definitions

        if not messages or messages[0].get("role") != MessageRole.SYSTEM:
            messages.insert(0, {"role": MessageRole.SYSTEM, "content": self.system_prompt})

        llm_config = self.config.llm_config.copy()
        if model_override:
            llm_config["model"] = model_override
        if temperature_override is not None:
            llm_config["temperature"] = temperature_override
        self._validate_llm_config(llm_config)

        tool_choice = "auto" if tools else "none"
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

        content_buffer = ""
        tool_calls_buffer = {}

        async for chunk in stream_generator:
            if not getattr(chunk, "choices", None):
                continue
            choice = chunk.choices[0]
            delta = getattr(choice, "delta", None) or getattr(choice, "message", None) or type("D", (), {})()

            if getattr(delta, "content", None):
                content_buffer += delta.content
                yield Event.delta(
                    call_id=context.call_id,
                    content=delta.content,
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    metadata=context.metadata,
                )

            if getattr(delta, "tool_calls", None):
                self._process_tool_call_deltas(delta.tool_calls, tool_calls_buffer)

            if getattr(choice, "finish_reason", None):
                break

        tool_calls_list = list(tool_calls_buffer.values())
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
        """Process tool call deltas from OpenAI streaming. API verified: openai v1.x"""
        if not tool_call_deltas:
            return
        for delta in tool_call_deltas:
            try:
                if not delta.id and delta.function and delta.function.arguments and tool_calls_buffer:
                    last_id = list(tool_calls_buffer.keys())[-1]
                    tool_calls_buffer[last_id]["function"]["arguments"] += delta.function.arguments
                    continue

                if delta.id not in tool_calls_buffer:
                    tool_calls_buffer[delta.id] = {
                        "id": delta.id,
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    }

                if delta.function:
                    if delta.function.name:
                        tool_calls_buffer[delta.id]["function"]["name"] += delta.function.name
                    if delta.function.arguments:
                        tool_calls_buffer[delta.id]["function"]["arguments"] += delta.function.arguments

            except Exception as e:
                logger.warning(f"Error processing tool call delta: {e}")
                continue

        for tool_call_id in list(tool_calls_buffer.keys()):
            if not tool_calls_buffer[tool_call_id].get("function", {}).get("name"):
                del tool_calls_buffer[tool_call_id]

    async def _execute_tool_calls(self, tool_calls: list[dict[str, Any]], context: ExecutionContext, content: str = "",
                                  model_override: str | None = None, temperature_override: float | None = None,
                                  max_tokens_override: int | None = None, top_p_override: float | None = None,
                                  frequency_penalty_override: float | None = None, presence_penalty_override: float | None = None,
                                  reasoning_effort: str | None = None, effective_capabilities: dict[str, bool] | None = None) -> AsyncIterator[Event]:
        """Execute tool calls concurrently and stream events."""
        if not tool_calls:
            return

        context.conversation_history.append(
            {
                "role": MessageRole.ASSISTANT,
                "content": content,
                "tool_calls": tool_calls,
            }
        )
        
        if context.conversation_id:
            try:
                from framework.services.conversation_service import ConversationService
                from datetime import datetime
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
                        "enable_reflection": self.config.enable_reflection,
                    },
                    "tool_choice": "auto",
                    "context_window_size": context.metrics_collector.get("context_window_size"),
                    "knowledge_bases": self.config.knowledge_bases,
                }
                await ConversationService.add_assistant_message(
                    conversation_id=context.conversation_id,
                    content=content,
                    message_id=f"msg_asst_{context.call_id}",
                    tool_calls=tool_calls,
                    llm_params=llm_params_snapshot,
                    metadata={
                        "call_id": context.call_id,
                        "parent_call_id": context.parent_call_id,
                        "has_tool_calls": True,
                        "timestamp": datetime.utcnow().isoformat(),
                    }
                )
            except Exception:
                pass

        event_queue = asyncio.Queue()
        tool_results = {}
        completed_tools = set()
        has_errors = False
        error_details = []

        async def execute_single_tool(tool_call):
            nonlocal has_errors
            tool_name = tool_call["function"]["name"]
            tool_call_id = tool_call["id"]
            try:
                tool_args = json.loads(tool_call["function"]["arguments"])
            except:
                tool_args = {}
            if context.conversation_id:
                try:
                    from framework.services.execution_service import ExecutionService
                    from framework.models.enums import ExecutionType
                    is_sub_agent = tool_name in self._sub_agents
                    exec_type = ExecutionType.SUB_AGENT if is_sub_agent else ExecutionType.TOOL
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
                except Exception:
                    pass

            tool = self.tool_manager.get_tool(tool_name)
            if tool is not None:
                try:
                    is_sub_agent_tool = tool_name in self._sub_agents

                    if is_sub_agent_tool:
                        async def execute_sub_agent_tool_with_retry():
                            tool_result = ""
                            tool_had_error = False
                            subagent_end_metrics = None
                            accumulated_content = ""
                            args = json.loads(tool_call["function"]["arguments"])
                            if not tool.func or not callable(tool.func):
                                raise ValueError(f"Sub-agent tool {tool_name} has no callable function")

                            try:
                                from ..models.executable import EventMetadata

                                sub_agent_icon = getattr(tool, "icon", None) or "cloud"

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

                            subagent_inner_call_id = None
                            subtree_call_ids = set()

                            async for event in tool.func(
                                **args,
                                parent_call_id=tool_call_id,
                                root_call_id=context.root_call_id,
                                verbose=context.verbose,
                                conversation_id=context.conversation_id,
                                message_id=context.message_id,
                            ):
                                if isinstance(event, Event):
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
                                            if context.verbose:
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
                                    if event.type == EventType.START:
                                        try:
                                            inner_role = None
                                            if isinstance(event.content, dict):
                                                inner_role = event.content.get("role")
                                            if (inner_role == "sub_agent") and (event.parent_call_id == tool_call_id):
                                                subagent_inner_call_id = event.call_id
                                                subtree_call_ids.add(event.call_id)
                                                continue
                                        except Exception:
                                            pass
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
                                        if context.verbose:
                                            await event_queue.put(event)
                                        continue

                                    if event.type == EventType.DELTA:
                                        if event.call_id and (event.call_id == subagent_inner_call_id):
                                            if isinstance(event.content, str):
                                                accumulated_content += event.content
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
                                            continue
                                        if context.verbose:
                                            await event_queue.put(event)
                                        else:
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

                                    if event.type == EventType.END and isinstance(event.content, dict):
                                        if subagent_inner_call_id and event.call_id == subagent_inner_call_id:
                                            final_result = event.content.get("result", "")
                                            if final_result:
                                                tool_result = final_result
                                            subagent_end_metrics = event.content
                                            continue
                                        if context.verbose:
                                            await event_queue.put(event)
                                        continue

                                    if event.type == EventType.ERROR:
                                        if subagent_inner_call_id and event.call_id == subagent_inner_call_id:
                                            tool_had_error = True
                                            tool_result = f"Sub-agent tool {tool_name} failed with error (see event stream)"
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
                                        if context.verbose:
                                            await event_queue.put(event)
                                        continue

                                else:
                                    if event and str(event).strip():
                                        tool_result = str(event)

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
                                verbose=context.verbose,
                                model_override=model_override,
                                temperature_override=temperature_override,
                            ):
                                await event_queue.put(event)

                                if event.type == EventType.END and isinstance(event.content, dict):
                                    final_result = event.content.get("result", "")
                                    if final_result:
                                        tool_result = str(final_result)
                                elif event.type == EventType.ERROR:
                                    tool_had_error = True
                                    tool_result = f"Tool {tool_name} failed with error (see event stream)"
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

            elif tool_name in self._sub_agents:
                try:
                    args = json.loads(tool_call["function"]["arguments"])
                    sub_agent = self._sub_agents[tool_name]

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
                            verbose=context.verbose,
                            conversation_id=context.conversation_id,
                            message_id=context.message_id,
                            conversation_history=context.conversation_history,
                            model_override=model_override,
                            temperature_override=temperature_override,
                        ):
                            await event_queue.put(event)

                            if event.type == EventType.DELTA and event.content is not None:
                                if isinstance(event.content, (dict, list)):
                                    sub_agent_result = event.content
                                elif isinstance(event.content, str) and event.content.strip():
                                    if not isinstance(sub_agent_result, (dict, list)):
                                        if isinstance(sub_agent_result, str):
                                            sub_agent_result += event.content
                                        else:
                                            sub_agent_result = event.content
                            elif event.type == EventType.END and isinstance(event.content, dict):
                                final_result = event.content.get("result", "")
                                if final_result:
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
                                subagent_end_metrics = None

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

                    sub_agent_result, sub_agent_had_error = await asyncio.wait_for(
                        RetryManager.execute_with_retry(
                            execute_sub_agent_with_retry,
                            self.tool_retry_config,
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
            if context.conversation_id:
                try:
                    from framework.services.execution_service import ExecutionService
                    tool_result_data = tool_results.get(tool_call_id, {})
                    result = tool_result_data.get("result")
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
                except Exception:
                    pass

            completed_tools.add(tool_call_id)
            if len(completed_tools) == len(tool_calls):
                await event_queue.put(None)

        for tool_call in tool_calls:
            asyncio.create_task(execute_single_tool(tool_call))

        while True:
            event = await event_queue.get()
            if event is None:
                break
            yield event

        for tool_call in tool_calls:
            tool_call_id = tool_call["id"]
            result = tool_results.get(tool_call_id)
            if result:
                content_for_history = serialize_tool_result(result["result"], result["tool_name"])

                context.conversation_history.append(
                    {
                        "role": MessageRole.TOOL,
                        "tool_call_id": tool_call_id,
                        "name": result["tool_name"],
                        "content": content_for_history,
                    }
                )
                if context.conversation_id:
                    try:
                        from framework.services.conversation_service import ConversationService
                        from datetime import datetime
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
                    except Exception:
                        pass

        if has_errors:
            yield Event.error(
                call_id=context.call_id,
                error_message=f"{len(error_details)} tool(s) failed",
                error_type="NestedToolError",
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
            )

        context.conversation_history = await self.memory_manager.manage_conversation_history(context.conversation_history)

    async def _do(self, input: str, context: ExecutionContext, max_turns: int | None = None,
                  model_override: str | None = None, temperature_override: float | None = None,
                  max_tokens_override: int | None = None, top_p_override: float | None = None,
                  frequency_penalty_override: float | None = None, presence_penalty_override: float | None = None,
                  reasoning_effort: str | None = None, enable_retrieval: bool | None = None,
                  enable_planning: bool | None = None, enable_reflection: bool | None = None,
                  selected_tools: list[str] | None = None, **kwargs) -> AsyncIterator[Event]:
        """Main agent orchestration: LLM conversation, tool execution, memory management."""
        self._ensure_initialized()

        try:
            _ = self.llm_service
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

        if not context.conversation_history or context.conversation_history[-1].get("role") != MessageRole.USER:
            context.conversation_history.append({"role": MessageRole.USER, "content": input})
        if context.conversation_id and context.message_id:
            try:
                from framework.services.conversation_service import ConversationService
                from datetime import datetime
                await ConversationService.add_user_message(
                    conversation_id=context.conversation_id,
                    content=input,
                    message_id=context.message_id,
                    metadata={
                        "call_id": context.call_id,
                        "timestamp": datetime.utcnow().isoformat(),
                    }
                )
            except Exception:
                pass

        context.conversation_history = await self.memory_manager.manage_conversation_history(context.conversation_history)

        max_turns = max_turns or self.config.max_turns
        turn = 0
        reflection_attempts = 0
        max_reflection_attempts = self.config.max_reflection_attempts or DEFAULT_MAX_REFLECTION_ATTEMPTS

        effective_capabilities = {
            "retrieval": enable_retrieval if enable_retrieval is not None else self.config.enable_retrieval,
            "planning": enable_planning if enable_planning is not None else self.config.enable_planning,
            "reflection": enable_reflection if enable_reflection is not None else self.config.enable_reflection,
        }

        if effective_capabilities["retrieval"]:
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

        if effective_capabilities["planning"]:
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
                if event.type == EventType.START and event.content.get("name") == "planning":
                    planning_call_id = event.call_id
                if (
                    event.type == EventType.END
                    and planning_call_id
                    and event.call_id == planning_call_id
                    and event.content
                    and isinstance(event.content.get("result"), dict)
                ):
                    planning_result = event.content["result"]

            if planning_result and not planning_result.get("steps") and planning_result.get("final_answer"):
                yield Event.delta(
                    call_id=context.call_id,
                    content=planning_result["final_answer"],
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    metadata=context.metadata,
                )
                return

        while turn <= max_turns:
            turn += 1

            content_buffer = ""
            tool_calls = []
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
                    if isinstance(event.content, dict) and "tool_calls" in event.content:
                        content_buffer = event.content.get("final_response", "")
                        tool_calls = event.content.get("tool_calls", [])
                        break
                    elif isinstance(event.content, str):
                        content_buffer += event.content
                        yield event
                elif event.type == EventType.ERROR:
                    error_message = (event.content or {}).get("error_message", "Unknown error")
                    error_type = (event.content or {}).get("error_type", "ChatError")
                    raise RuntimeError(f"{error_type}: {error_message}")

            if tool_calls:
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

                continue
            elif content_buffer:
                context.conversation_history.append({"role": MessageRole.ASSISTANT, "content": content_buffer})
                if context.conversation_id:
                    try:
                        from framework.services.conversation_service import ConversationService
                        from datetime import datetime
                        final_messages = context.conversation_history.copy()
                        if not final_messages or final_messages[0].get("role") != MessageRole.SYSTEM:
                            final_messages.insert(0, {"role": MessageRole.SYSTEM, "content": self.system_prompt})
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
                                "enable_reflection": self.config.enable_reflection,
                            },
                            "tool_choice": "none",
                            "context_window_size": context.metrics_collector.get("context_window_size"),
                            "knowledge_bases": self.config.knowledge_bases,
                            "messages_sent_to_llm": final_messages,
                        }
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
                    except Exception:
                        pass

                reflection_result = None
                if effective_capabilities["reflection"] and reflection_attempts < max_reflection_attempts:
                    reflection_attempts += 1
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
                        yield event
                        if event.type == EventType.START and event.content.get("name") == "reflection":
                            reflection_call_id = event.call_id
                        if (
                            event.type == EventType.END
                            and reflection_call_id
                            and event.call_id == reflection_call_id
                            and event.content
                            and isinstance(event.content.get("result"), dict)
                        ):
                            reflection_result = event.content["result"]

                    if reflection_result and not reflection_result.get("adequate", True):
                        critique = reflection_result.get("critique", "")
                        if critique:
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
                        continue

                if reflection_result:
                    if not hasattr(context.metadata, "additional_data"):
                        context.metadata.additional_data = {}
                    context.metadata.additional_data["reflection_adequate"] = reflection_result.get("adequate", True)
                    if not reflection_result.get("adequate", True):
                        context.metadata.additional_data["reflection_reason"] = reflection_result.get("critique", "")
                break

            else:
                raise RuntimeError(
                    f"LLM returned neither content nor tool calls on turn {turn}. "
                    f"This indicates an LLM service or configuration issue. "
                    f"Model: {model_override or self.config.llm_config.get('model', 'unknown')}"
                )

        if turn > max_turns:
            raise ValueError(f"Maximum conversation turns ({max_turns}) reached")
        if context.conversation_id:
            try:
                from framework.services.execution_service import ExecutionService
                from framework.models.enums import ExecutionType
                from framework.models.executable import ExecutionMetrics
                duration_ms = context.metrics_collector.get("duration_ms", 0)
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
                await ExecutionService.log_execution_metrics(
                    call_id=context.call_id,
                    conversation_id=context.conversation_id,
                    execution_type=ExecutionType.AGENT,
                    metrics=metrics,
                )
            except Exception:
                pass

    def to_dict(self) -> dict[str, Any]:
        """Convert agent to dictionary."""
        return {
            **super().to_dict(),
            "tool_count": len(self.list_tools()),
            "sub_agent_count": len(self.list_sub_agents()),
            "knowledge_base_count": len(self.list_knowledge_bases()),
            "capabilities": self.get_capabilities(),
            "llm_config": self._config_overrides.get("llm_config", {}),
            "system_prompt": self.system_prompt,
        }
