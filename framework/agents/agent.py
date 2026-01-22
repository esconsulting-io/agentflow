"""
Agent base class with tool management, sub-agent support, and LLM integration.

All execution follows the Executable protocol (run() → _do() → events).
"""
import asyncio
import contextlib
import json
from html.parser import HTMLParser
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import datetime, timezone
from functools import cached_property
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Optional, Union, cast
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from ..llm.llm_protocol import LLMService

from config.settings import (
    DEFAULT_AGENT_LLM_CONFIG,
    DEFAULT_AGENT_LLM_MODEL,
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

from ..llm.litellm_service import LiteLLMService
from ..llm.llm_protocol import LLMService
from ..llm.retry_manager import RetryManager
from ..logging.enhanced_logger import get_logger
from ..models.agent_models import AgentConfig
from ..models.core_models import RetryStrategy
from ..models.enums import ExecutionType, MessageRole
from framework.registry import global_tool_registry
from ..models.executable import (
    Event,
    EventType,
    Executable,
    ExecutionContext,
    ExecutionMetrics,
    EventMetadata,
)
from ..services import ServiceRegistry
from ..tools.tool import Tool
from ..tools.tool_manager import ToolManager
from ..utils.kwargs_utils import build_call_id, build_llm_overrides_simple
from ..utils.serialization import serialize_tool_result
from framework.prompts import build_prompt
from framework.prompts.builder import build_prompt_preview
from framework.prompts.templates import REFINEMENT_PROMPT
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.services.conversation_service import ConversationService
from framework.services.execution_service import ExecutionService
from framework.services.prompt_config_store import get_prompt_config
from framework.services.source_derivation import normalize_tool_calls, derive_sources_from_tool_calls, merge_sources
from framework.agents.conversation_memory import (
    ConversationMemoryManager,
    MemoryConfig,
)
from framework.tools.clean_validation import parse_tool_input_to_args
from framework.tools.discovery import import_internal_capability_modules

if TYPE_CHECKING:
    from framework.agents.agent_factory import AgentFactory
    from framework.agents.sub_agent import SubAgent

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
        # Prompt-config driven toggle for runtime datetime injection.
        # Cached to avoid repeated prompt-config store reads.
        self._include_datetime: bool | None = None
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
        has_any_capability = any((
            self.config.enable_retrieval,
            self.config.enable_planning,
            self.config.enable_reflection,
        ))
        if not has_any_capability:
            self._register_agent_specific_tools()
            return
        try:
            capability_tools = global_tool_registry.get_capability_tools()

            if not capability_tools:

                import_internal_capability_modules()
                capability_tools = global_tool_registry.get_capability_tools()

            self._register_tools(list(capability_tools.values()))
        except Exception as e:
            # Surface unexpected registry/tool issues without preventing agent startup.
            logger.warning(f"Failed to register capability tools for '{self.name}': {e}")
        self._register_agent_specific_tools()

    def _register_tools(self, tools: list[Tool]) -> int:
        """Register tools into the agent's ToolManager; returns count of newly registered tools."""
        tools_registered = 0
        for tool in tools:
            if not self.tool_manager.has_tool_id(tool.id):
                self.tool_manager.register_tool(tool)
                tools_registered += 1
        return tools_registered

    def _register_agent_specific_tools(self) -> None:
        """
        Register agent-specific tools from global registry.
        """
        try:
            agent_tools = global_tool_registry.get_tools_for_agent(self.name)
            tools_registered = self._register_tools(agent_tools)
            if tools_registered > 0:
                logger.info(f"Registered {tools_registered} tools for '{self.name}'")
        except Exception as e:
            logger.warning(f"Failed to register agent-specific tools for '{self.name}': {e}")

    def reload_tools_from_registry(self) -> int:
        """Reload agent-specific tools from global registry. Returns count of new tools."""
        try:
            return self._register_tools(global_tool_registry.get_tools_for_agent(self.name))
        except Exception as e:
            logger.warning(f"Failed to reload tools for '{self.name}': {e}")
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
            return ServiceRegistry.get("llm_service", LLMService)
        except ValueError:
            return self._auto_initialize_llm_service()

    @cached_property
    def memory_manager(self) -> "ConversationMemoryManager":
        """Get conversation memory manager with cached configuration."""
        return ConversationMemoryManager(
            MemoryConfig.from_agent(self),
            llm_service=self.llm_service,
        )

    def _auto_initialize_llm_service(self) -> "LLMService":
        """Auto-initialize LiteLLM service. API verified: litellm v1.x"""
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
            agent_config_key = self.identifier
            config = get_prompt_config(agent_config_key)
            if config:
                include_dt = config.get("include_datetime", True)
                self._include_datetime = bool(include_dt) if isinstance(include_dt, bool) else True

                result = build_prompt_preview(
                    agent_name=self.name,
                    selected_blocks=config.get("selected_blocks", []),
                    # Datetime is injected per-request in `_build_system_messages` so it stays fresh.
                    include_datetime=False,
                    custom_instructions=config.get("custom_instructions"),
                    block_overrides=config.get("block_overrides"),
                    custom_blocks=config.get("custom_blocks"),
                    block_order=config.get("block_order"),
                    agent_instance=self,
                )
                return result.get("full_prompt", result.get("preview", ""))

        except Exception as e:
            logger.warning(f"Failed to load saved prompt configuration for '{self.name}': {e}")
        result = build_prompt(
            agent_name=self.name,
            context=self.config.additional_context,
            custom_instructions=self.config.custom_instructions,
            # Datetime is injected per-request in `_build_system_messages` so it stays fresh.
            include_datetime=False,
        )
        return result.prompt

    def _build_system_messages(
        self, *, request_context: dict[str, Any] | None
    ) -> list[dict[str, Any]]:
        """
        Build the system message(s) to prepend for an LLM call.

        We intentionally keep the base agent system prompt as its own system message
        so LiteLLM prompt caching can remain effective even when we add per-user or
        per-request context in a second system message.
        """
        base_prompt = self.system_prompt
        messages: list[dict[str, Any]] = [{"role": MessageRole.SYSTEM, "content": base_prompt}]

        extra_blocks: list[str] = []
        personalization_block = self._build_personalization_block(request_context)
        if personalization_block:
            extra_blocks.append(personalization_block)

        request_context_block = self._build_request_context_block(request_context)
        if request_context_block:
            extra_blocks.append(request_context_block)

        if self._should_include_datetime(request_context):
            datetime_block = self._build_datetime_context_block(request_context)
            if datetime_block:
                extra_blocks.append(datetime_block)

        if extra_blocks:
            messages.append(
                {"role": MessageRole.SYSTEM, "content": "\n\n".join(extra_blocks)}
            )

        return messages

    def _should_include_datetime(self, request_context: dict[str, Any] | None) -> bool:
        """
        Determine whether to inject the runtime datetime block.

        Precedence:
        1) Explicit per-request override via request_context["include_datetime"] (if provided)
        2) Agent prompt configuration store (include_datetime flag)
        3) Default True
        """
        if isinstance(request_context, dict):
            override = request_context.get("include_datetime")
            if isinstance(override, bool):
                return override

        if isinstance(self._include_datetime, bool):
            return self._include_datetime

        try:
            config = get_prompt_config(self.identifier)
            if isinstance(config, dict) and "include_datetime" in config:
                include_dt = config.get("include_datetime", True)
                self._include_datetime = bool(include_dt) if isinstance(include_dt, bool) else True
                return self._include_datetime
        except Exception:
            pass

        self._include_datetime = True
        return True

    def _build_personalization_block(self, request_context: dict[str, Any] | None) -> str | None:
        if not isinstance(request_context, dict):
            return None

        personalization = request_context.get("personalization")
        if not isinstance(personalization, dict):
            return None

        base_style = personalization.get("baseStyleTone")
        about_user = personalization.get("aboutUser")
        custom_instructions = personalization.get("customInstructions")

        base_style = base_style.strip().lower() if isinstance(base_style, str) else "default"
        about_user = about_user.strip() if isinstance(about_user, str) else ""
        custom_instructions = (
            custom_instructions.strip() if isinstance(custom_instructions, str) else ""
        )

        if base_style == "default" and not about_user and not custom_instructions:
            return None

        lines: list[str] = [
            "<user_editable_context>",
            "The user provided the following information about themselves. This profile is shown in all conversations, but is usually not relevant.",
            'Before answering, silently decide if the request is directly related / related / tangentially related / not related to the profile. Only reference the profile when directly related.',
        ]

        if about_user:
            lines.extend(["", "About user:", f"```{about_user}```"])

        if custom_instructions:
            lines.extend(
                [
                    "",
                    "Response preferences:",
                    "Follow the instructions below naturally, without repeating, referencing, echoing, or mirroring any of their wording.",
                    "These instructions must guide your behavior silently and must not be mentioned explicitly.",
                    f"```{custom_instructions}```",
                ]
            )

        if base_style != "default":
            lines.extend(["", f"Base style and tone: {base_style}"])

        lines.append("</user_editable_context>")
        return "\n".join(lines).strip()

    def _build_request_context_block(self, request_context: dict[str, Any] | None) -> str | None:
        if not isinstance(request_context, dict):
            return None

        parts: list[str] = []

        context_lines: list[str] = []
        if request_context.get("user_name"):
            context_lines.append(f"Current user name: {request_context['user_name']}")
        if request_context.get("user_email"):
            context_lines.append(f"Current user email: {request_context['user_email']}")
        if request_context.get("user_timezone"):
            context_lines.append(f"User timezone: {request_context['user_timezone']}")
        if context_lines:
            parts.append("<request_context>\n" + "\n".join(context_lines) + "\n</request_context>")

        # Optional: pre-formatted Salesforce context block (already XML-ish).
        sfdc_block = request_context.get("salesforce_context")
        if isinstance(sfdc_block, str) and sfdc_block.strip():
            parts.append(sfdc_block.strip())

        defaults_block = request_context.get("salesforce_defaults")
        if isinstance(defaults_block, str) and defaults_block.strip():
            parts.append(defaults_block.strip())

        if not parts:
            return None
        return "\n\n".join(parts).strip()

    def _build_datetime_context_block(self, request_context: dict[str, Any] | None) -> str:
        """
        Per-request datetime block so "now" is always current.

        Includes UTC time always and, when available, the user's timezone-local time.
        """
        now_utc = datetime.now(timezone.utc).replace(microsecond=0)
        user_tz = None
        if isinstance(request_context, dict):
            tz = request_context.get("user_timezone")
            if isinstance(tz, str) and tz.strip():
                user_tz = tz.strip()

        lines: list[str] = ["<datetime>"]
        lines.append(f"  utc_iso: {now_utc.isoformat()}")
        lines.append(f"  utc_date: {now_utc.strftime('%Y-%m-%d')}")
        lines.append(f"  utc_time: {now_utc.strftime('%H:%M:%S')}")
        lines.append(f"  utc_day_of_week: {now_utc.strftime('%A')}")

        if user_tz:
            try:
                now_local = now_utc.astimezone(ZoneInfo(user_tz))
                lines.append(f"  user_timezone: {user_tz}")
                lines.append(f"  user_iso: {now_local.isoformat()}")
                lines.append(f"  user_date: {now_local.strftime('%Y-%m-%d')}")
                lines.append(f"  user_time: {now_local.strftime('%H:%M:%S')}")
                lines.append(f"  user_day_of_week: {now_local.strftime('%A')}")
            except Exception:
                # If timezone parsing fails, omit local fields (UTC is still present).
                pass

        lines.append("</datetime>")
        return "\n".join(lines).strip()

    @property
    def tool_retry_config(self) -> dict[str, Any]:
        """Get tool retry configuration."""
        if self._tool_retry_config is None:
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

        if getattr(agent, "role", None) == ExecutionType.SUB_AGENT:
            async def sub_agent_tool_wrapper(
                message: str = "",
                model: str | None = None,
                temperature: float | None = None,
                reasoning_effort: str | None = None,
                parent_call_id: str | None = None,
                root_call_id: str | None = None,
                verbose: bool = True,
                conversation_id: str | None = None,
                message_id: str | None = None,
                wrapper_call_id: str | None = None,
                **kwargs,
            ):
                final_result = None
                execute_as_tool = cast(Any, getattr(agent, "execute_as_tool", None))
                if execute_as_tool is None:
                    raise ValueError(f"Sub-agent '{agent.name}' does not implement execute_as_tool()")
                async for event in execute_as_tool(
                    message=message,
                    model=model,
                    temperature=temperature,
                    reasoning_effort=reasoning_effort,
                    parent_call_id=parent_call_id,
                    root_call_id=root_call_id,
                    verbose=verbose,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    call_id=wrapper_call_id,  # Use wrapper's call_id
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

            tool_schema = cast(Any, getattr(agent, "tool_schema", None))
            approval_config = None
            if hasattr(agent.__class__, "_agent_config"):
                approval_config = cast(Any, getattr(agent.__class__, "_agent_config")).get(
                    "approval_config"
                )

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

            sub_agent = await AgentFactory.create_from_db(
                agent_id, llm_service=self._llm_service
            )
            if sub_agent:
                self._sub_agents_cache[agent_id] = sub_agent
                return sub_agent
            return None

        except Exception as e:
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
        if not isinstance(knowledge_base, KnowledgeBase):
            raise ValueError(f"Expected KnowledgeBase instance, got {type(knowledge_base)}")
        if knowledge_base.name not in self._registered_knowledge_bases:
            self._registered_knowledge_bases.append(knowledge_base.name)

    def list_knowledge_bases(self) -> list[str]:
        """List available knowledge bases."""
        if self._registered_knowledge_bases:
            return self._registered_knowledge_bases.copy()
        try:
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
        tool_name = tool.name
        if context is None:
            context = ExecutionContext(
                call_id=build_call_id(f"tool_{tool_name}"),
                stream=True,
                verbose=False,
                conversation_history=[],
            )

        async for event in tool.run(
            input=json.dumps(arguments),
            call_id=context.call_id,
            parent_call_id=context.parent_call_id,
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
        request_context: dict[str, Any] | None = None,
    ) -> AsyncIterator[Event]:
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
            request_context=request_context,
        ):
            yield event

    def _resolve_selected_tool_definitions(self, selected_tools: list[str] | None):
        """
        Normalize and resolve tool definitions based on selected tool filters.

        No functional change: this centralizes the existing selection logic from `chat`.
        """
        if selected_tools is not None and len(selected_tools) > 0:
            if selected_tools == ["all"] or "all" in selected_tools:
                return self.get_tool_definitions
            return self.tool_manager.get_filtered_tool_definitions(tool_filter=selected_tools)
        if selected_tools is not None and len(selected_tools) == 0:
            return []
        return self.get_tool_definitions

    def _build_llm_params_snapshot(
        self,
        *,
        context: ExecutionContext,
        tool_choice: str,
        model_override: str | None = None,
        temperature_override: float | None = None,
        max_tokens_override: int | None = None,
        top_p_override: float | None = None,
        frequency_penalty_override: float | None = None,
        presence_penalty_override: float | None = None,
        reasoning_effort: str | None = None,
        effective_capabilities: dict[str, bool] | None = None,
        messages_sent_to_llm: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """
        Build the LLM params snapshot attached to persisted conversation messages.

        No functional change: this centralizes the existing dict construction.
        """
        snapshot: dict[str, Any] = {
            "model": model_override or self.config.llm_config.get("model", "unknown"),
            "temperature": temperature_override or self.config.llm_config.get("temperature", 0.7),
            "max_tokens": max_tokens_override or self.config.max_tokens,
            "top_p": top_p_override or self.config.top_p,
            "frequency_penalty": frequency_penalty_override or self.config.frequency_penalty,
            "presence_penalty": presence_penalty_override or self.config.presence_penalty,
            "reasoning_effort": reasoning_effort or self.config.reasoning_effort,
            "capabilities": effective_capabilities
            or {
                "enable_retrieval": self.config.enable_retrieval,
                "enable_planning": False,
                "enable_reflection": self.config.enable_reflection,
            },
            "tool_choice": tool_choice,
            "context_window_size": context.metrics_collector.get("context_window_size"),
            "knowledge_bases": self.config.knowledge_bases,
        }
        if messages_sent_to_llm is not None:
            snapshot["messages_sent_to_llm"] = messages_sent_to_llm
        return snapshot

    async def chat(
        self,
        messages: list[dict[str, Any]],
        context: ExecutionContext,
        model_override: str | None = None,
        temperature_override: float | None = None,
        max_tokens_override: int | None = None,
        top_p_override: float | None = None,
        frequency_penalty_override: float | None = None,
        presence_penalty_override: float | None = None,
        reasoning_effort: str | None = None,
        effective_capabilities: dict[str, bool] | None = None,
        selected_tools: list[str] | None = None,
        request_context: dict[str, Any] | None = None,
    ) -> AsyncIterator[Event]:
        """Chat with LLM and stream response. API verified: openai v1.x"""
        tools = self._resolve_selected_tool_definitions(selected_tools)

        system_messages = self._build_system_messages(request_context=request_context)
        if system_messages and (
            not messages
            or (
                messages[0].get("role") not in (MessageRole.SYSTEM, "system")
                and getattr(messages[0].get("role"), "value", None) != "system"
            )
        ):
            messages[0:0] = system_messages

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
            delta = getattr(choice, "delta", None) or getattr(choice, "message", None) or SimpleNamespace()

            if getattr(delta, "content", None):
                content_buffer += delta.content
                # Emit content delta
                yield Event.delta(
                    call_id=context.call_id,
                    content=delta.content,
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    metadata=context.metadata,
                    seq=context.next_seq(),
                )

            if getattr(delta, "tool_calls", None):
                self._process_tool_call_deltas(delta.tool_calls, tool_calls_buffer)

            if getattr(choice, "finish_reason", None):
                break

        # Filter out incomplete tool calls (e.g., fragments without a resolved function name).
        tool_calls_list = [
            tc
            for tc in tool_calls_buffer.values()
            if tc.get("id") and tc.get("function", {}).get("name")
        ]
        yield Event.delta(
            call_id=context.call_id,
            content={
                "final_response": content_buffer,
                "tool_calls": tool_calls_list,
            },
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
            seq=context.next_seq(),
        )

    def _process_tool_call_deltas(self, tool_call_deltas, tool_calls_buffer: dict[str, dict]) -> None:
        """Process tool call deltas from OpenAI streaming. API verified: openai v1.x"""
        if not tool_call_deltas:
            return
        for delta in tool_call_deltas:
            try:
                # Some streaming fragments may omit the tool call id; in that case, append to
                # the most recently seen tool call entry.
                delta_id = getattr(delta, "id", None)
                if not delta_id and getattr(delta, "function", None) and getattr(delta.function, "arguments", None) and tool_calls_buffer:
                    last_key = next(reversed(tool_calls_buffer))
                    tool_calls_buffer[last_key]["function"]["arguments"] += delta.function.arguments
                    continue

                if not delta_id:
                    continue

                if delta_id not in tool_calls_buffer:
                    tool_calls_buffer[delta_id] = {
                        "id": delta_id,
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    }

                if delta.function:
                    if delta.function.name:
                        tool_calls_buffer[delta_id]["function"]["name"] += delta.function.name
                    if delta.function.arguments:
                        tool_calls_buffer[delta_id]["function"]["arguments"] += delta.function.arguments

            except Exception as e:
                logger.warning(f"Error processing tool call delta: {e}")
                continue

    async def _execute_tool_calls(self, tool_calls: list[dict[str, Any]], context: ExecutionContext, content: str = "",
                                  model_override: str | None = None, temperature_override: float | None = None,
                                  max_tokens_override: int | None = None, top_p_override: float | None = None,
                                  frequency_penalty_override: float | None = None, presence_penalty_override: float | None = None,
                                  reasoning_effort: str | None = None, effective_capabilities: dict[str, bool] | None = None,
                                  sources: dict[str, Any] | None = None,
                                  request_context: dict[str, Any] | None = None) -> AsyncIterator[Event]:
        """Execute tool calls concurrently and stream events."""
        if not tool_calls:
            return

        def _record_context_error(op: str, exc: Exception) -> None:
            errors = context.get_custom_metrics().get("persistence_errors", [])
            if not isinstance(errors, list):
                errors = []
            errors.append({"op": op, "error_type": type(exc).__name__, "error_message": str(exc)})
            context.add_custom_metric("persistence_errors", errors)

        if context.conversation_history is None:
            context.conversation_history = []
        context.conversation_history.append(
            {
                "role": MessageRole.ASSISTANT,
                "content": content,
                "tool_calls": tool_calls,
            }
        )
        
        # Persist a single canonical assistant message per root call_id.
        # Tool/sub-agent executions are captured via tool_calls (and optional tool result messages),
        # not as standalone assistant chat bubbles.
        if context.conversation_id and context.parent_call_id is None:
            try:
                llm_params_snapshot = self._build_llm_params_snapshot(
                    context=context,
                    tool_choice="auto",
                    model_override=model_override,
                    temperature_override=temperature_override,
                    max_tokens_override=max_tokens_override,
                    top_p_override=top_p_override,
                    frequency_penalty_override=frequency_penalty_override,
                    presence_penalty_override=presence_penalty_override,
                    reasoning_effort=reasoning_effort,
                    effective_capabilities=effective_capabilities,
                )
                msg_id = f"msg_asst_{context.call_id}"
                existing = await ConversationService.get_message(msg_id)
                if existing is None:
                    base_meta: dict[str, Any] = {
                        "has_tool_calls": True,
                        "timestamp": datetime.utcnow().isoformat(),
                    }
                    if sources:
                        try:
                            hierarchy = await ExecutionService.get_execution_hierarchy(context.call_id)
                            normalized = normalize_tool_calls(hierarchy)
                            derived = derive_sources_from_tool_calls(normalized)
                            base_meta["sources"] = merge_sources(sources, derived)
                        except Exception:
                            base_meta["sources"] = sources
                    citations = self._extract_citations(content)
                    if citations:
                        base_meta["citations"] = citations
                    await ConversationService.add_message(
                        conversation_id=context.conversation_id,
                        role=MessageRole.ASSISTANT,
                        content=content,
                        message_id=msg_id,
                        tool_calls=tool_calls,
                        parent_call_id=None,
                        call_depth=0,
                        metadata=base_meta,
                        llm_params=llm_params_snapshot,
                        seq=context.next_seq(),
                        call_id=context.call_id,
                        root_call_id=context.call_id,
                    )
                else:
                    merged_meta = existing.metadata if isinstance(existing.metadata, dict) else {}
                    merged_meta = {
                        **merged_meta,
                        "has_tool_calls": True,
                    }
                    if sources:
                        try:
                            hierarchy = await ExecutionService.get_execution_hierarchy(context.call_id)
                            normalized = normalize_tool_calls(hierarchy)
                            derived = derive_sources_from_tool_calls(normalized)
                            merged_meta["sources"] = merge_sources(sources, derived)
                        except Exception:
                            merged_meta["sources"] = sources
                    citations = self._extract_citations(content)
                    if citations:
                        merged_meta["citations"] = citations
                    await ConversationService.update_message(
                        message_id=msg_id,
                        content=content,
                        tool_calls=tool_calls,
                        metadata=merged_meta,
                        llm_params=llm_params_snapshot,
                    )
            except Exception as e:
                _record_context_error("ConversationService.add_assistant_message", e)

        # Always allocate event queue - needed for approval events even when verbose=False.
        event_queue: asyncio.Queue[Event | None] = asyncio.Queue(maxsize=200)
        tool_results: dict[str, dict[str, Any]] = {}
        expected_tools = len(tool_calls)
        completed_count = 0
        has_errors = False
        error_details: list[dict[str, Any]] = []
        spawned_tasks: list[asyncio.Task[Any]] = []

        async def execute_single_tool(tool_call: dict[str, Any]) -> None:
            nonlocal has_errors, completed_count
            tool_name = (tool_call.get("function") or {}).get("name")
            tool_call_id = tool_call.get("id")
            raw_args = (tool_call.get("function") or {}).get("arguments", "")
            tool_args: dict[str, Any] = {}
            final_result: Any = None
            error_type_default = "ToolError"

            def _record_nested_error(err_tool_name: str, err_content: Any, fallback_type: str) -> None:
                nonlocal has_errors
                has_errors = True
                if isinstance(err_content, dict):
                    error_details.append(
                        {
                            "tool_name": err_tool_name,
                            "error_message": err_content.get("error_message", "Unknown error"),
                            "error_type": err_content.get("error_type", fallback_type),
                        }
                    )
                else:
                    error_details.append(
                        {
                            "tool_name": err_tool_name,
                            "error_message": str(err_content),
                            "error_type": fallback_type,
                        }
                    )

            try:
                if not tool_name or not tool_call_id:
                    raise ValueError("Malformed tool call (missing id or function.name)")

                tool_obj = self.tool_manager.get_tool(tool_name)
                is_sub_agent = tool_name in self._sub_agents
                error_type_default = "SubAgentError" if is_sub_agent and tool_obj is None else "ToolError"
                tool_args = parse_tool_input_to_args(
                    tool_name=tool_name,
                    raw_input=raw_args,
                    args_model=getattr(tool_obj, "args_schema", None) if tool_obj else None,
                )

                if context.conversation_id:
                    try:
                        exec_type = ExecutionType.SUB_AGENT if is_sub_agent else ExecutionType.TOOL
                        display_obj = tool_obj if tool_obj is not None else self._sub_agents.get(tool_name)
                        display_metadata = None
                        if display_obj:
                            display_metadata = {
                                "icon": getattr(display_obj, "icon", None),
                                "icon_color": getattr(display_obj, "icon_color", None),
                                "animation_type": getattr(display_obj, "animation_type", None),
                                "content_type": getattr(display_obj, "inferred_content_type", None),
                                "display_name": getattr(display_obj, "name", tool_name),
                                "description": getattr(display_obj, "description", None),
                                "source_type": getattr(display_obj, "source_type", None),
                            }
                        await ExecutionService.start_execution(
                            call_id=tool_call_id,
                            conversation_id=context.conversation_id,
                            tool_name=tool_name,
                            execution_type=exec_type,
                            input_data=tool_args,
                            message_id=context.message_id,
                            parent_call_id=context.call_id,
                            root_call_id=context.root_call_id,
                            call_depth=1,
                            display_metadata=display_metadata,
                            seq=context.next_seq(),
                        )
                    except Exception as e:
                        _record_context_error("ExecutionService.start_execution", e)

                # Unified execution loop for both tools and sub-agents (same Event protocol).
                if tool_obj is not None:
                    runner = tool_obj.run(
                        input=raw_args,
                        call_id=tool_call_id,
                        parent_call_id=context.call_id,
                        root_call_id=context.root_call_id,
                        stream=context.stream,
                        verbose=context.verbose,
                        conversation_id=context.conversation_id,
                        message_id=context.message_id,
                        model_override=model_override,
                        temperature_override=temperature_override,
                        request_context=request_context,
                    )
                elif is_sub_agent:
                    sub_agent = self._sub_agents[tool_name]
                    runner = sub_agent.run(
                        input=raw_args,
                        call_id=tool_call_id,
                        parent_call_id=context.call_id,
                        root_call_id=context.root_call_id,
                        stream=context.stream,
                        verbose=context.verbose,
                        conversation_id=context.conversation_id,
                        message_id=context.message_id,
                        conversation_history=context.conversation_history,
                        model_override=model_override,
                        temperature_override=temperature_override,
                        request_context=request_context,
                    )
                else:
                    raise ValueError(f"Unknown tool or sub-agent: {tool_name}")

                async for event in runner:
                    # When verbose=False, suppress most nested tool/sub-agent events.
                    # EXCEPTION: Approval events ALWAYS pass through so users can interact with them.
                    # Still consume all events to compute final_result and error status.
                    is_approval_event = event.type in (
                        EventType.APPROVAL_REQUIRED,
                        EventType.APPROVAL_PENDING,
                        EventType.APPROVAL_APPROVED,
                        EventType.APPROVAL_DENIED,
                        EventType.APPROVAL_MODIFIED,
                        EventType.APPROVAL_TIMEOUT,
                        EventType.APPROVAL_BYPASSED,
                        EventType.APPROVAL_ESCALATED,
                    )
                    if event_queue is not None and (context.verbose or is_approval_event):
                        await event_queue.put(event)
                    if event.type == EventType.END and isinstance(event.content, dict):
                        final_result = event.content.get("result")
                    elif event.type == EventType.ERROR:
                        _record_nested_error(tool_name, event.content, error_type_default)
                        # Capture error content so the LLM sees it in conversation history
                        final_result = event.content

                # Determine success from result content, not separate flag (avoids fragile coupling)
                is_error_result = isinstance(final_result, dict) and "error_message" in final_result
                tool_results[tool_call_id] = {
                    "tool_name": tool_name,
                    "result": final_result if final_result is not None else "",
                    "success": not is_error_result,
                }

            except Exception as e:
                has_errors = True
                safe_call_id = tool_call_id or context.call_id
                safe_tool_name = tool_name or "<unknown>"
                
                # Build structured error dict that serializer will recognize
                error_result: dict[str, Any] = {
                    "error_message": str(e),
                    "error_type": type(e).__name__,
                }
                
                # Preserve retryable hint from ToolError if available
                if (retryable := getattr(e, "is_retryable", None)) is not None:
                    error_result["retryable"] = retryable
                
                # Track for summary event (reuse error_result to avoid duplication)
                error_details.append({"tool_name": safe_tool_name, **error_result})
                
                if tool_call_id:
                    tool_results[tool_call_id] = {
                        "tool_name": safe_tool_name,
                        "result": error_result,
                        "success": False,
                    }
                # Only emit error events to queue when verbose=True (they're gated by Executable.run() anyway)
                if context.verbose:
                    with contextlib.suppress(Exception):
                        await event_queue.put(
                            Event.error(
                                call_id=safe_call_id,
                                error_message=str(e),
                                error_type=type(e).__name__,
                                parent_call_id=context.call_id,
                                root_call_id=context.root_call_id,
                                metadata=context.metadata,
                            )
                        )
            finally:
                if context.conversation_id and tool_call_id:
                    try:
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
                            error_info={"error_message": str(result)} if not tool_result_data.get("success") else None,
                            status="completed" if tool_result_data.get("success") else "failed",
                        )
                    except Exception as e:
                        _record_context_error("ExecutionService.complete_execution", e)
                completed_count += 1
                # Signal queue completion when all tools are done
                if completed_count == expected_tools:
                    with contextlib.suppress(Exception):
                        await event_queue.put(None)

        try:
            for tool_call in tool_calls:
                spawned_tasks.append(asyncio.create_task(execute_single_tool(tool_call)))

            # Always consume the event queue - approval events must pass through even when verbose=False.
            # The put() side already filters which events go into the queue.
            while True:
                event = await event_queue.get()
                if event is None:
                    break
                yield event
        finally:
            # If the parent execution is cancelled or exits early, ensure spawned tasks do not leak.
            for t in spawned_tasks:
                if not t.done():
                    t.cancel()

        for tool_call in tool_calls:
            tool_call_id = tool_call.get("id")
            if not tool_call_id:
                continue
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

        # When verbose=False, suppress nested-tool error events as well; the agent will still
        # receive tool outputs in conversation_history and can respond accordingly.
        if has_errors and context.verbose:
            yield Event.error(
                call_id=context.call_id,
                error_message=f"{len(error_details)} tool(s) failed",
                error_type="NestedToolError",
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
                seq=context.next_seq(),
            )

        context.conversation_history = await self.memory_manager.manage_conversation_history(
            context.conversation_history or []
        )

    async def _do(self, input: str, context: ExecutionContext, max_turns: int | None = None,
                  model_override: str | None = None, temperature_override: float | None = None,
                  max_tokens_override: int | None = None, top_p_override: float | None = None,
                  frequency_penalty_override: float | None = None, presence_penalty_override: float | None = None,
                  reasoning_effort: str | None = None,
                  enable_retrieval: bool | None = None, enable_planning: bool | None = None,
                  enable_reflection: bool | None = None, selected_tools: list[str] | None = None,
                  request_context: dict[str, Any] | None = None,
                  sources: dict[str, Any] | None = None,
                  **kwargs) -> AsyncIterator[Event]:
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
                seq=context.next_seq(),
                metadata=context.metadata,
            )
            return

        if context.conversation_history is None:
            context.conversation_history = []
        if not context.conversation_history or context.conversation_history[-1].get("role") != MessageRole.USER:
            context.conversation_history.append({"role": MessageRole.USER, "content": input})
        if context.conversation_id and context.message_id:
            try:
                await ConversationService.add_user_message(
                    conversation_id=context.conversation_id,
                    content=input,
                    message_id=context.message_id,
                    metadata={
                        "timestamp": datetime.utcnow().isoformat(),
                    },
                    seq=context.next_seq(),
                )
            except Exception:
                pass

        context.conversation_history = await self.memory_manager.manage_conversation_history(
            context.conversation_history or []
        )

        max_turns = max_turns or self.config.max_turns
        turn = 0
        completed = False
        reflection_attempts = 0
        max_reflection_attempts = self.config.max_reflection_attempts or DEFAULT_MAX_REFLECTION_ATTEMPTS

        effective_capabilities = {
            "retrieval": enable_retrieval if enable_retrieval is not None else self.config.enable_retrieval,
            "planning": enable_planning if enable_planning is not None else self.config.enable_planning,
            "reflection": enable_reflection if enable_reflection is not None else self.config.enable_reflection,
        }

        if effective_capabilities["retrieval"]:
            # Retrieval events are nested calls - Executable.run() handles verbose filtering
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
            # Planning events are nested calls - Executable.run() handles verbose filtering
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
                if event.type == EventType.START and isinstance(event.content, dict) and event.content.get("name") == "planning":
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
                    seq=context.next_seq(),
                )
                return

        while turn < max_turns:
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
                request_context=request_context,
            ):
                if event.type == EventType.DELTA:
                    if isinstance(event.content, dict) and "tool_calls" in event.content:
                        # Some LLM providers emit the terminal delta with an empty final_response
                        # even though we already received streamed text deltas. Never clobber the
                        # accumulated buffer with an empty final_response.
                        final_response = event.content.get("final_response", "")
                        if isinstance(final_response, str) and final_response:
                            content_buffer = final_response
                        tool_calls = event.content.get("tool_calls", []) or []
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
                    sources=sources,
                    request_context=request_context,
                ):
                    yield tool_event

                continue
            elif content_buffer:
                # If reflection is enabled, don't persist/commit the assistant response until
                # reflection approves it. This avoids multiple "final" assistant rows for the
                # same root call_id when reflection retries.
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
                        if event.type == EventType.START and isinstance(event.content, dict) and event.content.get("name") == "reflection":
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
                            refinement_message = REFINEMENT_PROMPT.format(critique=critique)
                            context.conversation_history.append(
                                {
                                    "role": MessageRole.SYSTEM,
                                    "content": refinement_message,
                                }
                            )
                        continue

                if context.conversation_id and context.parent_call_id is None:
                    try:
                        # Capture the messages that produced this assistant response (exclude the
                        # assistant response itself). This is used for debugging / reconstruction.
                        messages_sent_to_llm = context.conversation_history.copy()
                        if not messages_sent_to_llm or (
                            messages_sent_to_llm[0].get("role") not in (MessageRole.SYSTEM, "system")
                            and getattr(messages_sent_to_llm[0].get("role"), "value", None) != "system"
                        ):
                            messages_sent_to_llm[0:0] = self._build_system_messages(
                                request_context=request_context
                            )

                        llm_params_snapshot = self._build_llm_params_snapshot(
                            context=context,
                            tool_choice="none",
                            model_override=model_override,
                            temperature_override=temperature_override,
                            max_tokens_override=max_tokens_override,
                            top_p_override=top_p_override,
                            frequency_penalty_override=frequency_penalty_override,
                            presence_penalty_override=presence_penalty_override,
                            reasoning_effort=reasoning_effort,
                            effective_capabilities=effective_capabilities,
                            messages_sent_to_llm=messages_sent_to_llm,
                        )
                        msg_id = f"msg_asst_{context.call_id}"
                        existing = await ConversationService.get_message(msg_id)
                        existing_tool_calls = existing.tool_calls if existing is not None else None
                        existing_meta = existing.metadata if (existing and isinstance(existing.metadata, dict)) else {}
                        merged_meta = {
                            **existing_meta,
                            "turn": turn,
                            "is_final_response": True,
                        }
                        if sources:
                            try:
                                hierarchy = await ExecutionService.get_execution_hierarchy(context.call_id)
                                normalized = normalize_tool_calls(hierarchy)
                                derived = derive_sources_from_tool_calls(normalized)
                                merged_meta["sources"] = merge_sources(sources, derived)
                            except Exception:
                                merged_meta["sources"] = sources
                        citations = self._extract_citations(content_buffer)
                        if citations:
                            merged_meta["citations"] = citations
                        if existing is None:
                            await ConversationService.add_message(
                                conversation_id=context.conversation_id,
                                role=MessageRole.ASSISTANT,
                                content=content_buffer,
                                message_id=msg_id,
                                tool_calls=existing_tool_calls,
                                parent_call_id=None,
                                call_depth=0,
                                metadata={
                                    **merged_meta,
                                    "timestamp": datetime.utcnow().isoformat(),
                                },
                                llm_params=llm_params_snapshot,
                                seq=context.next_seq(),
                                call_id=context.call_id,
                                root_call_id=context.call_id,
                            )
                        else:
                            await ConversationService.update_message(
                                message_id=msg_id,
                                content=content_buffer,
                                tool_calls=existing_tool_calls,
                                metadata=merged_meta,
                                llm_params=llm_params_snapshot,
                            )
                    except Exception:
                        pass

                # Commit the assistant response to in-memory conversation history only after
                # it passes reflection (or reflection is disabled).
                context.conversation_history.append({"role": MessageRole.ASSISTANT, "content": content_buffer})

                if reflection_result:
                    if context.metadata is None:
                        context.metadata = EventMetadata()
                    context.metadata.additional_data["reflection_adequate"] = reflection_result.get("adequate", True)
                    if not reflection_result.get("adequate", True):
                        context.metadata.additional_data["reflection_reason"] = reflection_result.get("critique", "")
                completed = True
                break

            else:
                raise RuntimeError(
                    f"LLM returned neither content nor tool calls on turn {turn}. "
                    f"This indicates an LLM service or configuration issue. "
                    f"Model: {model_override or self.config.llm_config.get('model', 'unknown')}"
                )

        if not completed and turn >= max_turns:
            raise ValueError(f"Maximum conversation turns ({max_turns}) reached")
        if context.conversation_id:
            try:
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

    @staticmethod
    def _extract_citations(content: str | None) -> list[dict[str, Any]]:
        """
        Extract inline <cite ...>[n]</cite> tags from assistant content into a structured list.

        This supports top-level message payload promotion (citations) without requiring the
        frontend to re-parse raw HTML/markdown for indexing.
        """
        if not content or not isinstance(content, str):
            return []

        class _CiteHTMLParser(HTMLParser):
            def __init__(self) -> None:
                # convert_charrefs keeps entities consistent; strict=False tolerates imperfect markup.
                super().__init__(convert_charrefs=True)
                self._in_cite = False
                self._current_attrs: dict[str, str] = {}
                self._current_text_parts: list[str] = []
                self.citations: list[dict[str, Any]] = []

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                if tag.lower() != "cite":
                    return
                self._in_cite = True
                self._current_text_parts = []
                self._current_attrs = {k: (v or "") for k, v in attrs}

            def handle_endtag(self, tag: str) -> None:
                if tag.lower() != "cite" or not self._in_cite:
                    return
                label = "".join(self._current_text_parts).strip()
                attrs = dict(self._current_attrs)

                n: int | None = None
                if label.startswith("[") and label.endswith("]"):
                    inner = label[1:-1]
                    if inner.isdigit():
                        try:
                            n = int(inner)
                        except Exception:
                            n = None

                ctype = (attrs.get("type") or attrs.get("kind") or "").strip().lower() or None
                cid = (attrs.get("id") or "").strip() or None

                self.citations.append(
                    {
                        "n": n,
                        "label": label,
                        "type": ctype,
                        "id": cid,
                        "attributes": attrs,
                    }
                )

                self._in_cite = False
                self._current_text_parts = []
                self._current_attrs = {}

            def handle_data(self, data: str) -> None:
                if self._in_cite:
                    self._current_text_parts.append(data)

        parser = _CiteHTMLParser()
        try:
            parser.feed(content)
            parser.close()
        except Exception:
            # If parsing fails, fail closed (no citations) rather than risking bad extraction.
            return []
        return parser.citations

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
