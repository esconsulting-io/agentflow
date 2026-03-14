"""
Agent base class with tool management, sub-agent support, and LLM integration.

All execution follows the Executable protocol (run() → _do() → events).
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timezone
from functools import cached_property
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar, Optional, Union, cast
from zoneinfo import ZoneInfo

from config.settings import (
    DEFAULT_AGENT_LLM_MODEL,
    DEFAULT_LLM_TIMEOUT,
    DEFAULT_MAX_REFLECTION_ATTEMPTS,
    DEFAULT_TOOL_BACKOFF_FACTOR,
    DEFAULT_TOOL_MAX_RETRIES,
    DEFAULT_TOOL_RETRY_DELAY,
    DEFAULT_TOOL_TIMEOUT,
)
from framework.agents.conversation_memory import (
    ConversationMemoryManager,
    MemoryConfig,
)
from framework.agents.tool_executor import ToolExecutor, remap_history_seq_map
from framework.database.base import (
    is_execution_request_part_type,
    is_execution_response_part_type,
)
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.llm.litellm_service import InvalidPreviousResponseIdError, LiteLLMService
from framework.llm.llm_protocol import LLMService, ResponseMetadata
from framework.llm.retry_manager import RetryManager
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AgentConfig
from framework.models.core_models import RetryStrategy
from framework.models.enums import ExecutionType, MessageRole
from framework.models.executable import Event, EventMetadata, EventType, Executable, ExecutionContext, ExecutionMetrics
from framework.prompts import PromptBuilder, build_prompt
from framework.prompts.context_aggregation import (
    TURN_INPUT_ENRICHMENT_KEY,
    extract_turn_input_content,
)
from framework.prompts.templates import REFINEMENT_PROMPT
from framework.registry import global_tool_registry
from framework.services import ServiceRegistry
from framework.services.conversation_service import ConversationService
from framework.services.execution_service import ExecutionService
from framework.streaming.artifact_middleware import ArtifactMiddleware
from framework.tools.discovery import import_internal_capability_modules
from framework.tools.tool import Tool
from framework.tools.tool_manager import ToolManager
from framework.utils.kwargs_utils import build_call_id, build_llm_overrides_simple

if TYPE_CHECKING:
    pass

logger = get_logger()

RuntimePromptBlockBuilder = Callable[[], Awaitable[str]]


class Agent(Executable):
    """
    Agent with tool management, sub-agent delegation, and LLM conversation.

    Configuration is managed through AgentConfig, which can come from:
    - Decorators (@agent, @sub_agent) - stored as class._agent_config
    - Constructor arguments - merged with class config
    - Database records (via AgentFactory)
    """

    # Class-level config from decorator (set by @agent decorator)
    _agent_config: ClassVar[AgentConfig | None] = None
    runtime_prompt_block_builders: ClassVar[dict[str, RuntimePromptBlockBuilder]] = {}

    def _validate_llm_config(self, llm_config: dict[str, Any]) -> None:
        """Validate required LLM configuration."""
        if "model" not in llm_config or "temperature" not in llm_config:
            raise ValueError(f"Agent '{self.name}' missing required 'model' or 'temperature' in llm_config")

    def __init__(
        self,
        config: AgentConfig | None = None,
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
        enable_retrieval: bool | None = None,
        enable_planning: bool | None = None,
        enable_reflection: bool | None = None,
        max_reflection_attempts: int | None = None,
        max_turns: int | None = None,
        max_conversation_messages: int | None = None,
        target_conversation_messages: int | None = None,
        preserve_recent_turns: int | None = None,
        **config_overrides,
    ):
        """
        Initialize the Agent.

        Configuration is merged from multiple sources (highest to lowest priority):
        1. Constructor kwargs
        2. Class-level config from @agent/@sub_agent decorator
        3. AgentConfig defaults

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
            max_turns: Maximum conversation turns before stopping
            max_conversation_messages: Maximum total messages before pruning
            target_conversation_messages: Target number of messages after pruning
            preserve_recent_turns: Always preserve this many recent complete turns
            **config_overrides: Additional configuration overrides
        """
        # Get class-level config from decorator (if any)
        class_config = getattr(self.__class__, "_agent_config", None)

        # Build kwargs dict with only non-None values
        kwargs_config: dict[str, Any] = {}
        if name is not None:
            kwargs_config["name"] = name
        if description is not None:
            kwargs_config["description"] = description
        if icon is not None:
            kwargs_config["icon"] = icon
        if llm_config is not None:
            kwargs_config["llm_config"] = llm_config
        if reasoning_effort is not None:
            kwargs_config["reasoning_effort"] = reasoning_effort
        if max_tokens is not None:
            kwargs_config["max_tokens"] = max_tokens
        if top_p is not None:
            kwargs_config["top_p"] = top_p
        if frequency_penalty is not None:
            kwargs_config["frequency_penalty"] = frequency_penalty
        if presence_penalty is not None:
            kwargs_config["presence_penalty"] = presence_penalty
        if system_prompt is not None:
            kwargs_config["system_prompt"] = system_prompt
        if enable_retrieval is not None:
            kwargs_config["enable_retrieval"] = enable_retrieval
        if enable_planning is not None:
            kwargs_config["enable_planning"] = enable_planning
        if enable_reflection is not None:
            kwargs_config["enable_reflection"] = enable_reflection
        if max_reflection_attempts is not None:
            kwargs_config["max_reflection_attempts"] = max_reflection_attempts
        if max_turns is not None:
            kwargs_config["max_turns"] = max_turns
        if max_conversation_messages is not None:
            kwargs_config["max_conversation_messages"] = max_conversation_messages
        if target_conversation_messages is not None:
            kwargs_config["target_conversation_messages"] = target_conversation_messages
        if preserve_recent_turns is not None:
            kwargs_config["preserve_recent_turns"] = preserve_recent_turns

        # Add any additional config overrides
        kwargs_config.update({k: v for k, v in config_overrides.items() if v is not None})

        # Use class name as default only when name is absent across all inputs.
        # Explicit config from DB must remain authoritative.
        has_name_in_override_config = bool(config and config.name)
        if (
            "name" not in kwargs_config
            and (class_config is None or not class_config.name)
            and not has_name_in_override_config
        ):
            kwargs_config["name"] = self.__class__.__name__

        # Merge configurations: class_config < explicit config < kwargs_config
        self.config = AgentConfig.merge(class_config, config, **kwargs_config)

        # Initialize Executable with resolved config values
        resolved_label = self.config.label or getattr(self.__class__, "_agent_label", None)
        super().__init__(
            name=self.config.name,
            description=self.config.description,
            label=resolved_label,
            icon=self.config.icon,
        )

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
        has_any_capability = any(
            (
                self.config.enable_retrieval,
                self.config.enable_planning,
                self.config.enable_reflection,
            )
        )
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
            logger.warning(f"Failed to register capability tools for '{self.name}': {e}", exc_info=True)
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

        result = build_prompt(
            agent_name=self.name,
            context=self.config.additional_context,
            custom_instructions=self.config.custom_instructions,
            # Datetime is injected per-request in `_build_system_messages` so it stays fresh.
            include_datetime=False,
        )
        return result.prompt

    def _get_runtime_prompt_configuration(self, request_context: dict[str, Any] | None) -> dict[str, Any] | None:
        """Resolve per-request prompt configuration by canonical agent ID key."""
        if not isinstance(request_context, dict):
            return None

        prompt_configurations = request_context.get("prompt_configurations")
        if not isinstance(prompt_configurations, dict):
            return None

        if not isinstance(self._db_agent_id, str) or not self._db_agent_id:
            return None

        config = prompt_configurations.get(self._db_agent_id)
        return config if isinstance(config, dict) else None

    def _build_configured_system_prompt(self, prompt_config: dict[str, Any]) -> str | None:
        """Build a runtime prompt from stored prompt configuration."""
        selected_blocks = prompt_config.get("selected_blocks")
        if not isinstance(selected_blocks, list) or not selected_blocks:
            return None

        try:
            builder = PromptBuilder(self.name)
            selected_block_ids = {b for b in selected_blocks if isinstance(b, str)}
            for block_id in builder.blocks:
                builder.blocks[block_id].enabled = block_id in selected_block_ids

            # Datetime is injected per-request in _build_system_messages.
            builder.set_datetime(False)

            block_overrides = prompt_config.get("block_overrides")
            if isinstance(block_overrides, dict):
                builder.set_block_overrides(block_overrides)

            custom_blocks = prompt_config.get("custom_blocks")
            if isinstance(custom_blocks, list):
                builder.set_custom_blocks(custom_blocks)

            block_order = prompt_config.get("block_order")
            if isinstance(block_order, list):
                builder.set_block_order([b for b in block_order if isinstance(b, str)])

            custom_instructions = prompt_config.get("custom_instructions")
            if isinstance(custom_instructions, str):
                builder.set_custom_instructions(custom_instructions)
            elif isinstance(self.config.custom_instructions, str):
                builder.set_custom_instructions(self.config.custom_instructions)

            result = builder.build(additional_context=self.config.additional_context)
            return result.prompt
        except Exception as e:
            logger.warning(f"Failed to build configured system prompt for '{self.name}': {e}")
            return None

    def _build_system_messages(self, *, request_context: dict[str, Any] | None) -> list[dict[str, Any]]:
        """
        Build the system message(s) to prepend for an LLM call.

        We intentionally keep the base agent system prompt as its own system message
        so LiteLLM prompt caching can remain effective even when we add per-user or
        per-request context in a second system message.
        """
        prompt_config = self._get_runtime_prompt_configuration(request_context)
        configured_prompt = self._build_configured_system_prompt(prompt_config) if prompt_config else None
        base_prompt = configured_prompt or self.system_prompt
        messages: list[dict[str, Any]] = [{"role": MessageRole.SYSTEM, "content": base_prompt}]

        extra_blocks: list[str] = []
        personalization_block = self._build_personalization_block(request_context)
        if personalization_block:
            extra_blocks.append(personalization_block)

        request_context_block = self._build_request_context_block(request_context)
        if request_context_block:
            extra_blocks.append(request_context_block)

        if self.role == ExecutionType.SUB_AGENT and self.config.max_turns:
            extra_blocks.append(
                f"You have a limit of {self.config.max_turns} tool-calling turns per invocation. Plan accordingly."
            )

        if extra_blocks:
            messages.append({"role": MessageRole.SYSTEM, "content": "\n\n".join(extra_blocks)})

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

        prompt_config = self._get_runtime_prompt_configuration(request_context)
        if isinstance(prompt_config, dict):
            config_include_datetime = prompt_config.get("include_datetime")
            if isinstance(config_include_datetime, bool):
                return config_include_datetime

        if isinstance(self._include_datetime, bool):
            return self._include_datetime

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
        custom_instructions = custom_instructions.strip() if isinstance(custom_instructions, str) else ""

        if base_style == "default" and not about_user and not custom_instructions:
            return None

        lines: list[str] = [
            "<user_editable_context>",
            "The user provided the following information about themselves. This profile is shown in all conversations, but is usually not relevant.",
            "Before answering, silently decide if the request is directly related / related / tangentially related / not related to the profile. Only reference the profile when directly related.",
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

    async def _prepare_request_context(
        self, request_context: dict[str, Any] | None, _context: ExecutionContext
    ) -> dict[str, Any]:
        """
        Prepare per-request prompt context before LLM execution.
        """
        ctx = dict(request_context) if isinstance(request_context, dict) else {}
        block_builders = (
            self.runtime_prompt_block_builders if isinstance(self.runtime_prompt_block_builders, dict) else {}
        )
        if not block_builders:
            return ctx

        raw_blocks = ctx.get("runtime_prompt_blocks")
        blocks = (
            {
                key: value.strip()
                for key, value in raw_blocks.items()
                if isinstance(key, str) and isinstance(value, str) and value.strip()
            }
            if isinstance(raw_blocks, dict)
            else {}
        )
        ctx["runtime_prompt_blocks"] = blocks

        missing_keys = [key for key in block_builders if key not in blocks]
        if not missing_keys:
            return ctx

        results = await asyncio.gather(
            *(block_builders[key]() for key in missing_keys),
            return_exceptions=True,
        )
        for key, result in zip(missing_keys, results, strict=False):
            if isinstance(result, Exception):
                logger.warning(
                    "Runtime prompt block '%s' failed for agent '%s': %s",
                    key,
                    self.name,
                    result,
                )
                continue
            if isinstance(result, str) and result.strip():
                blocks[key] = result.strip()
        return ctx

    def _build_request_context_block(self, request_context: dict[str, Any] | None) -> str | None:
        if not isinstance(request_context, dict):
            return None

        parts: list[str] = []

        context_lines: list[str] = []
        if request_context.get("user_name"):
            context_lines.append(f"Name: {request_context['user_name']}")
        if request_context.get("user_email"):
            context_lines.append(f"Email: {request_context['user_email']}")
        if request_context.get("user_company"):
            context_lines.append(f"Company: {request_context['user_company']}")
        if request_context.get("user_title"):
            context_lines.append(f"Title: {request_context['user_title']}")
        if request_context.get("user_department"):
            context_lines.append(f"Department: {request_context['user_department']}")
        if request_context.get("user_is_manager"):
            context_lines.append("Role: Manager")
        if request_context.get("user_timezone"):
            context_lines.append(f"Timezone: {request_context['user_timezone']}")
        if context_lines:
            parts.append("<current_user>\n" + "\n".join(context_lines) + "\n</current_user>")

        runtime_prompt_blocks = request_context.get("runtime_prompt_blocks")
        if isinstance(runtime_prompt_blocks, dict):
            for block in runtime_prompt_blocks.values():
                if isinstance(block, str) and block.strip():
                    parts.append(block.strip())

        if not parts:
            return None
        return "\n\n".join(parts).strip()

    @staticmethod
    def _is_user_message_role(role: Any) -> bool:
        if role in (MessageRole.USER, "user"):
            return True
        return getattr(role, "value", None) == "user"

    @staticmethod
    def _append_reminder_to_user_content(
        content: Any,
        reminder_block: str,
    ) -> Any:
        """Append reminder text to user content while preserving content shape."""
        if isinstance(content, str):
            base = content.rstrip()
            return f"{base}\n\n{reminder_block}" if base else reminder_block
        if isinstance(content, list):
            updated = list(content)
            updated.append({"type": "text", "text": reminder_block})
            return updated
        if content is None:
            return reminder_block
        return f"{str(content).rstrip()}\n\n{reminder_block}"

    def _build_runtime_system_reminders(self, request_context: dict[str, Any] | None) -> list[str]:
        """
        Build composable LLM-only reminder blocks injected into the active user turn.

        Returns a list so new reminder types can be appended here without changing
        the injection contract in _inject_system_reminders_into_messages.
        """
        reminders: list[str] = []

        if self._should_include_datetime(request_context):
            reminder = self._try_build_reminder("datetime", self._build_datetime_context_block, request_context)
            if reminder:
                reminders.append(reminder)

        return reminders

    @staticmethod
    def _try_build_reminder(reminder_type: str, builder, request_context: dict[str, Any] | None) -> str | None:
        try:
            content = builder(request_context)
        except Exception as e:
            logger.debug("Failed to build system reminder '%s': %s", reminder_type, e)
            return None
        if not isinstance(content, str) or not content.strip():
            return None
        return f'<system_reminder type="{reminder_type}">\n{content.strip()}\n</system_reminder>'

    def _inject_system_reminders_into_messages(
        self,
        *,
        messages: list[dict[str, Any]],
        request_context: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        """
        Inject runtime reminders into the latest user message for the active turn.

        This modifies only the outbound LLM message copy (not persisted conversation
        history), so reminders remain invisible in the user-facing timeline.
        """
        reminders = self._build_runtime_system_reminders(request_context)
        if not reminders:
            return messages

        latest_user_idx: int | None = None
        for index in range(len(messages) - 1, -1, -1):
            if self._is_user_message_role(messages[index].get("role")):
                latest_user_idx = index
                break
        if latest_user_idx is None:
            return messages

        reminder_block = "<system_reminders>\n" + "\n\n".join(reminders) + "\n</system_reminders>"

        updated_messages = list(messages)
        original = updated_messages[latest_user_idx]
        updated = dict(original)
        updated["content"] = self._append_reminder_to_user_content(
            original.get("content"),
            reminder_block,
        )
        updated_messages[latest_user_idx] = updated
        return updated_messages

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
            except Exception as e:
                # If timezone parsing fails, omit local fields (UTC is still present).
                logger.debug(f"Skipping invalid user timezone '{user_tz}': {e}")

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
            approval_config = getattr(agent.__class__, "_approval_config", None)

            sub_agent_tool = Tool(
                func=sub_agent_tool_wrapper,
                name=agent.name,
                description=agent.description or f"Sub-agent: {agent.name}",
                label=getattr(agent, "label", None) or getattr(agent.__class__, "_agent_label", None),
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
        self._ensure_initialized()
        return self.tool_manager.list_tools(format="names")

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
            logger.error(f"Failed to load sub-agent {agent_id}: {e}", exc_info=True)
            return None

    def list_sub_agent_ids(self) -> list[str]:
        """
        List registered sub-agent IDs (database-driven architecture).

        Returns:
            List of sub-agent database UUIDs
        """
        return self._sub_agent_ids.copy()

    @property
    def tool_definitions(self) -> list[dict[str, Any]]:
        """Get OpenAI-compatible tool definitions for registered tools."""
        return self.tool_manager.get_openai_tools()

    def get_capabilities(self) -> dict[str, bool]:
        """Get agent capabilities."""
        return {
            "retrieval": self.config.enable_retrieval,
            "planning": self.config.enable_planning,
            "reflection": self.config.enable_reflection,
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
        return self._registered_knowledge_bases.copy()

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

    async def call_tool(
        self, tool_or_name: Union[str, "Tool"], arguments: dict[str, Any], context: ExecutionContext | None = None
    ) -> AsyncIterator[Event]:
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

    @staticmethod
    async def _rebuild_llm_history_from_parts(
        conversation_id: str,
        parent_call_id: str | None = None,
        include_seq_map: bool = False,
    ) -> list[dict[str, Any]] | tuple[list[dict[str, Any]], list[int | None]]:
        """Rebuild LLM-compatible conversation history from conversation_parts.

        Fetches ALL parts for the conversation, then filters to the relevant
        scope. For root-level (parent_call_id=None), includes user/agent parts
        at root AND their direct children (tool/sub-agent results).
        """
        # Fetch all parts and build a parent lookup so we can include
        # tool results that are children of root-level agent call_ids.
        all_parts = await ConversationService.get_conversation_parts(
            conversation_id,
            limit=None,
        )
        if not all_parts:
            return ([], []) if include_seq_map else []

        # Separate root parts and build children index
        root_parts: list = []
        children_by_parent: dict[str, list] = {}
        for p in all_parts:
            if p.parent_call_id is None:
                root_parts.append(p)
            else:
                children_by_parent.setdefault(p.parent_call_id, []).append(p)

        # Determine which parts to process based on requested scope
        if parent_call_id is None:
            # Root scope: root parts + direct tool/sub-agent children of root agents
            root_agent_call_ids = {p.call_id for p in root_parts if p.part_type == "agent" and p.call_id}
            scoped_parts = list(root_parts)
            for call_id in root_agent_call_ids:
                for child in children_by_parent.get(call_id, []):
                    if is_execution_request_part_type(child.part_type) or is_execution_response_part_type(
                        child.part_type
                    ):
                        scoped_parts.append(child)
            scoped_parts.sort(key=lambda p: p.seq if p.seq is not None else 0)
        else:
            # Sub-agent scope: only parts under the given parent
            scoped_parts = children_by_parent.get(parent_call_id, [])
            scoped_parts.sort(key=lambda p: p.seq if p.seq is not None else 0)

        if not scoped_parts:
            return ([], []) if include_seq_map else []

        from framework.utils.serialization import serialize_tool_result

        history: list[dict[str, Any]] = []
        history_seq_map: list[int | None] = []
        i = 0
        n = len(scoped_parts)
        request_parts_by_call_id: dict[str, Any] = {}
        response_parts_by_call_id: dict[str, Any] = {}

        for scoped_part in scoped_parts:
            call_id = scoped_part.call_id
            if not isinstance(call_id, str) or not call_id.strip():
                continue
            if is_execution_request_part_type(scoped_part.part_type):
                existing_request = request_parts_by_call_id.get(call_id)
                if existing_request is not None and existing_request.part_id != scoped_part.part_id:
                    raise ValueError(
                        "Invariant violation while rebuilding history: duplicate execution request rows "
                        f"for call_id='{call_id}' (conversation_id={conversation_id}, "
                        f"parent_call_id={parent_call_id})"
                    )
                request_parts_by_call_id[call_id] = scoped_part
            elif is_execution_response_part_type(scoped_part.part_type):
                existing_response = response_parts_by_call_id.get(call_id)
                if existing_response is not None and existing_response.part_id != scoped_part.part_id:
                    raise ValueError(
                        "Invariant violation while rebuilding history: duplicate execution response rows "
                        f"for call_id='{call_id}' (conversation_id={conversation_id}, "
                        f"parent_call_id={parent_call_id})"
                    )
                response_parts_by_call_id[call_id] = scoped_part

        for response_call_id in response_parts_by_call_id:
            if response_call_id not in request_parts_by_call_id:
                raise ValueError(
                    "Invariant violation while rebuilding history: orphan execution response "
                    f"'{response_call_id}' without matching request "
                    f"(conversation_id={conversation_id}, parent_call_id={parent_call_id})"
                )

        def _append_history_message(message: dict[str, Any], seq: int | None) -> None:
            history.append(message)
            history_seq_map.append(seq)

        def _max_seq(values: list[int | None]) -> int | None:
            ints = [v for v in values if isinstance(v, int)]
            return max(ints) if ints else None

        def _min_seq(values: list[int | None]) -> int | None:
            ints = [v for v in values if isinstance(v, int)]
            return min(ints) if ints else None

        def _build_tool_calls(tool_parts: list[Any]) -> list[dict[str, Any]]:
            tool_calls: list[dict[str, Any]] = []
            for tp in tool_parts:
                tool_call_id = tp.call_id
                if not isinstance(tool_call_id, str) or not tool_call_id.strip():
                    raise ValueError(
                        "Invariant violation while rebuilding history: "
                        f"tool/sub-agent part missing call_id "
                        f"(conversation_id={conversation_id}, parent_call_id={parent_call_id})"
                    )
                tool_calls.append(
                    {
                        "id": tool_call_id,
                        "type": "function",
                        "function": {
                            "name": tp.tool_name or "",
                            "arguments": json.dumps(tp.input_data) if tp.input_data else "{}",
                        },
                    }
                )
            return tool_calls

        def _response_part_for_request(tp: Any) -> Any | None:
            tool_call_id = tp.call_id
            if not isinstance(tool_call_id, str) or not tool_call_id.strip():
                return None
            return response_parts_by_call_id.get(tool_call_id)

        def _build_tool_result(tp: Any) -> str:
            response_part = _response_part_for_request(tp)
            source_part = response_part or tp

            if source_part.output_data:
                return serialize_tool_result(source_part.output_data, source_part.tool_name)
            if source_part.error_info:
                return (
                    json.dumps(source_part.error_info)
                    if isinstance(source_part.error_info, dict)
                    else str(source_part.error_info)
                )
            if tp.status in {"running", "queued", "processing"} and response_part is None:
                return json.dumps(
                    {
                        "status": tp.status,
                        "mode": "non_blocking",
                        "tool_call_id": tp.call_id,
                    }
                )
            if source_part.status == "cancelled":
                return json.dumps(
                    {
                        "status": "cancelled",
                        "tool_call_id": tp.call_id,
                    }
                )
            if source_part.status == "failed":
                return "Tool call failed"
            return ""

        def _append_tool_results(tool_parts: list[Any]) -> None:
            def _tool_result_seq(tp: Any) -> int | None:
                response_part = _response_part_for_request(tp)
                seq_source = response_part if response_part is not None else tp
                return seq_source.seq if isinstance(seq_source.seq, int) else None

            seq_cache: dict[str, int | None] = {}
            for tp in tool_parts:
                call_id = tp.call_id
                if isinstance(call_id, str) and call_id.strip():
                    seq_cache[call_id] = _tool_result_seq(tp)

            for tp in sorted(
                tool_parts,
                key=lambda part: (
                    seq_cache.get(part.call_id, 0) or 0,
                    str(part.call_id or ""),
                ),
            ):
                tool_call_id = tp.call_id
                if not isinstance(tool_call_id, str) or not tool_call_id.strip():
                    raise ValueError(
                        "Invariant violation while rebuilding history: "
                        f"tool/sub-agent part missing call_id "
                        f"(conversation_id={conversation_id}, parent_call_id={parent_call_id})"
                    )
                result_content = _build_tool_result(tp)
                _append_history_message(
                    {
                        "role": MessageRole.TOOL,
                        "tool_call_id": tool_call_id,
                        "name": tp.tool_name,
                        "content": result_content or "No output",
                    },
                    seq_cache.get(tool_call_id),
                )

        def _collect_tool_request_parts(start_index: int) -> tuple[list[Any], int]:
            tool_parts: list[Any] = []
            idx = start_index
            while idx < n and is_execution_request_part_type(scoped_parts[idx].part_type):
                tool_parts.append(scoped_parts[idx])
                idx += 1
            return tool_parts, idx

        def _append_assistant_tool_turn(
            tool_parts: list[Any],
            content: str | None = None,
            *,
            force_empty_content: bool = False,
            seq_hint: int | None = None,
        ) -> None:
            msg: dict[str, Any] = {
                "role": MessageRole.ASSISTANT,
                "tool_calls": _build_tool_calls(tool_parts),
            }
            if content:
                msg["content"] = content
            elif force_empty_content:
                msg["content"] = ""
            _append_history_message(msg, seq_hint)
            _append_tool_results(tool_parts)

        def _normalize_role(role: Any) -> str:
            if hasattr(role, "value"):
                role = role.value
            return str(role)

        def _validate_tool_turn_integrity() -> None:
            declared_tool_call_ids: list[str] = []
            declared_tool_call_id_set: set[str] = set()
            seen_tool_result_ids: set[str] = set()

            for msg in history:
                role = _normalize_role(msg.get("role"))
                if role == "assistant":
                    tool_calls = msg.get("tool_calls")
                    if not tool_calls:
                        continue
                    for tool_call in tool_calls:
                        tool_call_id = tool_call.get("id")
                        if not isinstance(tool_call_id, str) or not tool_call_id.strip():
                            raise ValueError(
                                "Invariant violation while rebuilding history: assistant tool call missing id "
                                f"(conversation_id={conversation_id}, parent_call_id={parent_call_id})"
                            )
                        if tool_call_id in declared_tool_call_id_set:
                            raise ValueError(
                                "Invariant violation while rebuilding history: duplicate assistant tool call id "
                                f"'{tool_call_id}' (conversation_id={conversation_id}, parent_call_id={parent_call_id})"
                            )
                        declared_tool_call_id_set.add(tool_call_id)
                        declared_tool_call_ids.append(tool_call_id)
                    continue

                if role == "tool":
                    tool_call_id = msg.get("tool_call_id")
                    if not isinstance(tool_call_id, str) or not tool_call_id.strip():
                        raise ValueError(
                            "Invariant violation while rebuilding history: tool message missing tool_call_id "
                            f"(conversation_id={conversation_id}, parent_call_id={parent_call_id})"
                        )
                    if tool_call_id not in declared_tool_call_id_set:
                        raise ValueError(
                            "Invariant violation while rebuilding history: orphan tool result "
                            f"'{tool_call_id}' without matching assistant tool_call "
                            f"(conversation_id={conversation_id}, parent_call_id={parent_call_id})"
                        )
                    seen_tool_result_ids.add(tool_call_id)

            missing_results = [
                tool_call_id for tool_call_id in declared_tool_call_ids if tool_call_id not in seen_tool_result_ids
            ]
            if missing_results:
                raise ValueError(
                    "Invariant violation while rebuilding history: assistant tool calls missing tool results "
                    f"{missing_results} (conversation_id={conversation_id}, parent_call_id={parent_call_id})"
                )

        while i < n:
            part = scoped_parts[i]

            if part.part_type == "user":
                try:
                    enrichment_data = part.enrichment_data if isinstance(part.enrichment_data, dict) else {}
                    replay_content = extract_turn_input_content(enrichment_data.get(TURN_INPUT_ENRICHMENT_KEY))
                except ValueError as exc:
                    raise ValueError(
                        "Invariant violation while rebuilding history: invalid persisted user turn input "
                        f"(conversation_id={conversation_id}, part_id={part.part_id})"
                    ) from exc
                user_content = replay_content if replay_content is not None else (part.content or "")
                _append_history_message(
                    {"role": MessageRole.USER, "content": user_content},
                    part.seq if isinstance(part.seq, int) else None,
                )
                i += 1

            elif part.part_type == "system":
                _append_history_message(
                    {"role": MessageRole.SYSTEM, "content": part.content or ""},
                    part.seq if isinstance(part.seq, int) else None,
                )
                i += 1

            elif part.part_type == "agent":
                # Collect consecutive agent text segments
                agent_texts: list[str] = []
                agent_seqs: list[int | None] = []
                while i < n and scoped_parts[i].part_type == "agent":
                    if scoped_parts[i].content:
                        agent_texts.append(scoped_parts[i].content)
                    agent_seqs.append(scoped_parts[i].seq if isinstance(scoped_parts[i].seq, int) else None)
                    i += 1

                tool_parts, i = _collect_tool_request_parts(i)

                content = "\n\n".join(agent_texts) if agent_texts else None

                if tool_parts:
                    tool_seqs = [tp.seq if isinstance(tp.seq, int) else None for tp in tool_parts]
                    # Assistant tool-call message must stay ordered before tool results.
                    seq_hint = _max_seq(agent_seqs)
                    if seq_hint is None:
                        seq_hint = _min_seq(tool_seqs)
                    _append_assistant_tool_turn(tool_parts, content, seq_hint=seq_hint)
                else:
                    if content:
                        _append_history_message(
                            {"role": MessageRole.ASSISTANT, "content": content},
                            _max_seq(agent_seqs),
                        )

            elif is_execution_request_part_type(part.part_type):
                tool_parts, i = _collect_tool_request_parts(i)
                tool_seqs = [tp.seq if isinstance(tp.seq, int) else None for tp in tool_parts]
                # Tool-only legacy turns still need assistant tool-call before tool results.
                seq_hint = _min_seq(tool_seqs)
                _append_assistant_tool_turn(tool_parts, force_empty_content=True, seq_hint=seq_hint)
            elif is_execution_response_part_type(part.part_type):
                i += 1
            else:
                i += 1

        _validate_tool_turn_integrity()
        if include_seq_map:
            return history, history_seq_map
        return history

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

        # Build scoped sub-agent memory if no explicit history provided
        if conversation_history is None and context.conversation_id:
            try:
                prior_parts = await ConversationService.get_sub_agent_history(
                    conversation_id=context.conversation_id,
                    tool_name=agent_name,
                    before_seq=context.seq_counter,
                )
                if prior_parts:
                    conversation_history = self._build_sub_agent_scoped_history(prior_parts)
            except Exception as e:
                logger.warning(
                    f"Failed to load scoped sub-agent history for conversation "
                    f"'{context.conversation_id}' and sub-agent '{agent_name}': {e}"
                )
                conversation_history = []

        async for event in sub_agent.run(
            input=message,
            call_id=build_call_id("subagent"),
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            stream=context.stream,
            verbose=context.verbose,
            conversation_id=context.conversation_id,
            message_id=context.message_id,
            conversation_history=conversation_history or [],
            initial_seq=context.seq_counter,
            request_context=request_context,
        ):
            yield event

    @staticmethod
    def _build_sub_agent_scoped_history(parts: list[Any] | None) -> list[dict[str, Any]]:
        """Convert persisted sub-agent user/agent parts into LLM history messages.

        Consecutive agent segments (e.g. pre-tool and post-tool text from one
        invocation) are merged into a single assistant message so the LLM sees
        a clean user/assistant alternation.
        """
        history: list[dict[str, Any]] = []
        for part in parts or []:
            if part.part_type == "user" and part.content:
                history.append({"role": "user", "content": part.content})
            elif part.part_type == "agent" and part.content:
                if history and history[-1]["role"] == "assistant":
                    history[-1]["content"] += "\n\n" + part.content
                else:
                    history.append({"role": "assistant", "content": part.content})
        return history

    @staticmethod
    def _history_contains_interrupted_tool_turn(messages: list[dict[str, Any]]) -> bool:
        def _role(msg: dict[str, Any]) -> str:
            r = msg.get("role")
            return r.value if hasattr(r, "value") else str(r)

        awaiting_follow_up = False
        for message in messages:
            role = _role(message)
            if role == "assistant":
                has_tool_calls = isinstance(message.get("tool_calls"), list) and message["tool_calls"]
                if has_tool_calls:
                    awaiting_follow_up = True
                elif awaiting_follow_up:
                    awaiting_follow_up = False
                continue
            if role == "tool":
                continue
            if role == "user" and awaiting_follow_up:
                return True
        return awaiting_follow_up

    def _resolve_selected_tool_definitions(self, selected_tools: list[str] | None):
        """
        Normalize and resolve tool definitions based on selected tool filters.
        """
        if selected_tools is not None:
            if not selected_tools:
                return []
            if "all" in selected_tools:
                return self.tool_definitions
            return self.tool_manager.get_filtered_tool_definitions(tool_filter=selected_tools)
        return self.tool_definitions

    async def _record_text_segment_safe(
        self,
        *,
        context: ExecutionContext,
        parent_call_id: str | None,
        content: str,
        seq: int | None,
        phase: str,
        extra_metadata: dict[str, Any] | None = None,
    ) -> None:
        """Persist assistant text segment and continue on persistence failure."""
        if not context.conversation_id:
            return
        try:
            await ExecutionService.record_text_segment(
                conversation_id=context.conversation_id,
                call_id=context.call_id,
                parent_call_id=parent_call_id,
                root_call_id=context.root_call_id,
                content=content,
                seq=seq,
                extra_metadata=extra_metadata,
            )
        except Exception as e:
            logger.error(
                "record_text_segment (%s) failed: %s | conv=%s call=%s seq=%s len=%d",
                phase,
                e,
                context.conversation_id,
                context.call_id,
                seq,
                len(content),
                exc_info=True,
            )

    async def _record_reasoning_segment_safe(
        self,
        *,
        context: ExecutionContext,
        parent_call_id: str | None,
        content: str,
        seq: int | None,
        fallback_content_seq: int | None,
        phase: str,
    ) -> None:
        """Persist reasoning text with the same metadata contract everywhere."""
        if not content:
            return
        reasoning_seq = seq
        if reasoning_seq is None:
            reasoning_seq = max(fallback_content_seq - 1, 0) if fallback_content_seq else 0
        await self._record_text_segment_safe(
            context=context,
            parent_call_id=parent_call_id,
            content=content,
            seq=reasoning_seq,
            phase=phase,
            extra_metadata={
                "content_type": "reasoning",
                "show_in_timeline": bool(parent_call_id),
            },
        )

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
        selected_tools: list[str] | None = None,
        request_context: dict[str, Any] | None = None,
    ) -> AsyncIterator[Event]:
        """Chat with LLM and stream response."""
        tools = self._resolve_selected_tool_definitions(selected_tools)
        # Never mutate caller-provided message history in place.
        working_messages = list(messages)

        system_messages = self._build_system_messages(request_context=request_context)
        if system_messages and (
            not working_messages
            or (
                working_messages[0].get("role") not in (MessageRole.SYSTEM, "system")
                and getattr(working_messages[0].get("role"), "value", None) != "system"
            )
        ):
            working_messages[0:0] = system_messages

        working_messages = self._inject_system_reminders_into_messages(
            messages=working_messages,
            request_context=request_context,
        )

        llm_config = self.config.llm_config.copy()
        if model_override:
            llm_config["model"] = model_override
        if temperature_override is not None:
            llm_config["temperature"] = temperature_override
        self._validate_llm_config(llm_config)
        target_model = llm_config["model"]
        current_response_provider = target_model.split("/")[0] if "/" in target_model else "openai"
        if current_response_provider not in ("openai", "xai"):
            current_response_provider = None

        tool_choice = "auto" if tools else "none"
        response_metadata: ResponseMetadata = {}
        last_response_id = context.custom_metrics.get("last_response_id")
        last_response_provider = context.custom_metrics.get("last_response_provider")
        if (
            current_response_provider
            and last_response_provider == current_response_provider
            and isinstance(last_response_id, str)
            and last_response_id.strip()
        ):
            response_metadata["previous_response_id"] = last_response_id.strip()
        create_response_kwargs = {
            "messages": working_messages,
            "model": target_model,
            "temperature": llm_config["temperature"],
            "stream": True,
            "tools": tools,
            "tool_choice": tool_choice,
            "context": context,
            "max_tokens": max_tokens_override,
            "top_p": top_p_override,
            "frequency_penalty": frequency_penalty_override,
            "presence_penalty": presence_penalty_override,
            "reasoning_effort": reasoning_effort,
            "response_metadata": response_metadata,
        }
        try:
            stream_generator = await asyncio.wait_for(
                self.llm_service.create_response(**create_response_kwargs),
                timeout=self._llm_timeout,
            )
        except InvalidPreviousResponseIdError as e:
            logger.warning(
                "Clearing stale previous_response_id '%s' for conversation '%s' before "
                "retrying model '%s' with full history",
                e.previous_response_id,
                context.conversation_id,
                e.model,
            )
            context.custom_metrics.pop("last_response_id", None)
            context.custom_metrics.pop("last_response_provider", None)
            if context.conversation_id and not context.parent_call_id:
                try:
                    await ConversationService.clear_last_response_id(context.conversation_id)
                except Exception as clear_error:
                    logger.warning(
                        "Failed to clear stale last_response_id for conversation '%s': %s",
                        context.conversation_id,
                        clear_error,
                    )
            response_metadata.clear()
            stream_generator = await asyncio.wait_for(
                self.llm_service.create_response(**create_response_kwargs),
                timeout=self._llm_timeout,
            )

        content_buffer = ""  # Raw LLM output (for logging/debugging)
        processed_buffer = ""  # Processed output with artifact markers
        tool_calls_buffer = {}
        reasoning_content_buffer = ""

        # Create artifact middleware for processing artifact XML during streaming.
        # Clients receive structured artifact markers instead of raw XML.
        artifact_middleware = None
        if context.conversation_id:
            msg_id_for_artifacts = f"msg_asst_{context.call_id}"
            artifact_middleware = ArtifactMiddleware(context.conversation_id, msg_id_for_artifacts)

        # Intentionally drain the full stream (no early break on finish_reason)
        # so LiteLLM can finalize primary_* custom metrics.
        async for chunk in stream_generator:
            # Check cancellation during streaming for responsive cancellation
            if context.cancellation_token and context.cancellation_token.is_set():
                from framework.cancellation import OperationCancelled

                raise OperationCancelled(context.call_id)

            if not getattr(chunk, "choices", None):
                continue
            choice = chunk.choices[0]
            delta = getattr(choice, "delta", None) or getattr(choice, "message", None) or SimpleNamespace()

            if getattr(delta, "content", None):
                content_buffer += delta.content

                # Process through artifact middleware if available
                if artifact_middleware:
                    processed_content = await artifact_middleware.process_chunk(delta.content)
                    if processed_content:  # May be empty while buffering artifact
                        processed_buffer += processed_content
                        yield Event.delta(
                            call_id=context.call_id,
                            content=processed_content,
                            parent_call_id=context.parent_call_id,
                            root_call_id=context.root_call_id,
                            metadata=context.metadata,
                            seq=context.next_seq(),
                        )
                else:
                    # No middleware, emit raw content
                    processed_buffer += delta.content
                    yield Event.delta(
                        call_id=context.call_id,
                        content=delta.content,
                        parent_call_id=context.parent_call_id,
                        root_call_id=context.root_call_id,
                        metadata=context.metadata,
                        seq=context.next_seq(),
                    )

            # Stream reasoning content to the client as it arrives
            if getattr(delta, "reasoning_content", None):
                reasoning_metadata: dict[str, Any] = {}
                if getattr(delta, "reasoning_summary_index", None) is not None:
                    reasoning_metadata["reasoning_summary_index"] = delta.reasoning_summary_index
                if getattr(delta, "reasoning_item_id", None):
                    reasoning_metadata["reasoning_item_id"] = delta.reasoning_item_id
                reasoning_content_buffer += delta.reasoning_content
                yield Event.delta(
                    call_id=context.call_id,
                    content=delta.reasoning_content,
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    metadata=EventMetadata(
                        content_type="reasoning",
                        show_in_timeline=bool(context.parent_call_id),
                        additional_data=reasoning_metadata,
                    ),
                    seq=context.next_seq(),
                )

            if getattr(delta, "tool_calls", None):
                self._process_tool_call_deltas(delta.tool_calls, tool_calls_buffer)

        # Flush any remaining content from artifact middleware
        if artifact_middleware:
            final_content = await artifact_middleware.flush()
            if final_content:
                processed_buffer += final_content
                yield Event.delta(
                    call_id=context.call_id,
                    content=final_content,
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    metadata=context.metadata,
                    seq=context.next_seq(),
                )

        # Filter out incomplete tool calls (e.g., fragments without a resolved function name).
        tool_calls_list = [
            tc for tc in tool_calls_buffer.values() if tc.get("id") and tc.get("function", {}).get("name")
        ]

        # If the completed event carried a structured summary that wasn't already
        # streamed via reasoning deltas, emit it now (covers bridge providers).
        completed_summary = response_metadata.get("reasoning_summary")
        if completed_summary and not reasoning_content_buffer:
            yield Event.delta(
                call_id=context.call_id,
                content=completed_summary,
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=EventMetadata(
                    content_type="reasoning",
                    show_in_timeline=bool(context.parent_call_id),
                ),
                seq=context.next_seq(),
            )

        reasoning_summary = completed_summary or reasoning_content_buffer or None

        # Store response_id for cross-turn chaining on native Responses API models.
        # Non-native providers (Anthropic, Gemini) are invisible to chaining.
        resp_id = response_metadata.get("response_id")
        if current_response_provider and resp_id:
            context.add_custom_metric("last_response_id", resp_id)
            context.add_custom_metric("last_response_provider", current_response_provider)
            if context.conversation_id and not context.parent_call_id:
                try:
                    await ConversationService.set_last_response_id(
                        context.conversation_id,
                        resp_id,
                        current_response_provider,
                    )
                except Exception as e:
                    logger.warning(
                        "Failed to persist last_response_id for conversation '%s': %s",
                        context.conversation_id,
                        e,
                    )
        elif current_response_provider:
            context.custom_metrics.pop("last_response_id", None)
            context.custom_metrics.pop("last_response_provider", None)
            if context.conversation_id and not context.parent_call_id:
                try:
                    await ConversationService.clear_last_response_id(context.conversation_id)
                except Exception as e:
                    logger.warning(
                        "Failed to clear last_response_id for conversation '%s': %s",
                        context.conversation_id,
                        e,
                    )

        # Use processed_buffer (with artifact markers) as the final response
        # This ensures database storage and client see consistent content
        yield Event.delta(
            call_id=context.call_id,
            content={
                "final_response": processed_buffer,
                "tool_calls": tool_calls_list,
                "reasoning_summary": reasoning_summary,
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
                if (
                    not delta_id
                    and getattr(delta, "function", None)
                    and getattr(delta.function, "arguments", None)
                    and tool_calls_buffer
                ):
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
        request_context: dict[str, Any] | None = None,
        **kwargs,
    ) -> AsyncIterator[Event]:
        """Main agent orchestration: LLM conversation, tool execution, memory management."""
        self._ensure_initialized()
        execution_start = time.perf_counter()

        # Set agent context for KB access filtering in tools
        from framework.context.tool_context import set_agent_id

        set_agent_id(self.config.agent_id)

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

        try:
            request_context = await self._prepare_request_context(request_context, context)
        except Exception as e:
            logger.warning(
                "Runtime request context preparation failed for agent '%s': %s",
                self.name,
                e,
            )
            request_context = dict(request_context) if isinstance(request_context, dict) else {}

        if context.conversation_history is None:
            context.conversation_history = []
        # Reconstruct history from conversation_parts if we have a conversation_id
        # but no pre-populated history. Only for root-level agents; sub-agents
        # receive scoped history from call_sub_agent().
        history_seq_map = kwargs.pop("conversation_history_seq_map", None)
        if not isinstance(history_seq_map, list):
            existing_seq_map = context.conversation_history_seq_map
            history_seq_map = existing_seq_map if isinstance(existing_seq_map, list) else None
        if not context.conversation_history and context.conversation_id and not context.parent_call_id:
            try:
                result = await self._rebuild_llm_history_from_parts(
                    context.conversation_id,
                    parent_call_id=None,
                    include_seq_map=True,
                )
                context.conversation_history, history_seq_map = result
            except Exception as e:
                logger.warning(
                    f"Failed to rebuild LLM history from parts for conversation '{context.conversation_id}': {e}"
                )
        context.conversation_history_seq_map = history_seq_map
        if history_seq_map is not None and len(history_seq_map) != len(context.conversation_history):
            raise ValueError(
                "Invariant violation: conversation_history_seq_map length does not match "
                f"conversation_history length (seq_map={len(history_seq_map)}, "
                f"history={len(context.conversation_history)})"
            )
        current_model = model_override or self.config.llm_config.get("model")
        current_response_provider = (
            current_model.split("/")[0] if isinstance(current_model, str) and "/" in current_model else "openai"
        )
        if current_response_provider not in ("openai", "xai"):
            current_response_provider = None
        if current_response_provider and context.conversation_id and not context.parent_call_id:
            existing_response_id = context.custom_metrics.get("last_response_id")
            existing_response_provider = context.custom_metrics.get("last_response_provider")
            has_matching_context_response = (
                isinstance(existing_response_id, str)
                and existing_response_id.strip()
                and existing_response_provider == current_response_provider
            )
            if not has_matching_context_response:
                try:
                    persisted_response_id = await ConversationService.get_last_response_id(
                        context.conversation_id,
                        provider=current_response_provider,
                    )
                    if persisted_response_id:
                        context.add_custom_metric("last_response_id", persisted_response_id)
                        context.add_custom_metric(
                            "last_response_provider",
                            current_response_provider,
                        )
                        has_matching_context_response = True
                except Exception as e:
                    logger.warning(
                        "Failed to load last_response_id for conversation '%s': %s",
                        context.conversation_id,
                        e,
                    )
            if (
                has_matching_context_response
                and self._history_contains_interrupted_tool_turn(context.conversation_history)
            ):
                logger.info(
                    "Clearing previous_response_id for conversation '%s' before starting a new user turn "
                    "because the rebuilt history still contains an interrupted tool turn",
                    context.conversation_id,
                )
                context.custom_metrics.pop("last_response_id", None)
                context.custom_metrics.pop("last_response_provider", None)
                try:
                    await ConversationService.clear_last_response_id(context.conversation_id)
                except Exception as e:
                    logger.warning(
                        "Failed to clear interrupted last_response_id for conversation '%s': %s",
                        context.conversation_id,
                        e,
                    )
        if not context.conversation_history or context.conversation_history[-1].get("role") != MessageRole.USER:
            context.conversation_history.append({"role": MessageRole.USER, "content": input})
            if history_seq_map is not None:
                history_seq_map.append(None)

        pre_prune_history = list(context.conversation_history)
        pre_prune_seq_map = list(history_seq_map) if history_seq_map is not None else None
        context.conversation_history = await self.memory_manager.manage_conversation_history(
            context.conversation_history or [],
            conversation_id=(context.conversation_id if not context.parent_call_id else None),
            seq_map=history_seq_map,
        )
        history_seq_map = remap_history_seq_map(
            prior_history=pre_prune_history,
            prior_seq_map=pre_prune_seq_map,
            pruned_history=context.conversation_history,
        )
        if history_seq_map is not None:
            context.conversation_history_seq_map = history_seq_map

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
                if (
                    event.type == EventType.START
                    and isinstance(event.content, dict)
                    and event.content.get("name") == "planning"
                ):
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
            content_segment_start_seq: int = 0
            reasoning_segment_start_seq: int | None = None
            tool_calls = []
            turn_reasoning = ""
            async for event in self.chat(
                messages=context.conversation_history.copy(),
                context=context,
                model_override=model_override,
                temperature_override=temperature_override,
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
                            # If the provider sent no streamable text deltas and only populated
                            # final_response in the terminal marker, synthesize a visible delta
                            # so UI timelines keep assistant text/tool ordering intact.
                            if not content_buffer:
                                synthetic_seq = event.seq if isinstance(event.seq, int) else context.next_seq()
                                content_buffer = final_response
                                content_segment_start_seq = synthetic_seq
                                yield Event.delta(
                                    call_id=context.call_id,
                                    content=final_response,
                                    parent_call_id=context.parent_call_id,
                                    root_call_id=context.root_call_id,
                                    metadata=context.metadata,
                                    seq=synthetic_seq,
                                )
                            # If we already streamed text, append only the missing suffix.
                            # This avoids duplicate text when providers also echo final_response.
                            elif final_response.startswith(content_buffer):
                                missing_suffix = final_response[len(content_buffer) :]
                                if missing_suffix:
                                    synthetic_seq = event.seq if isinstance(event.seq, int) else context.next_seq()
                                    content_buffer = final_response
                                    yield Event.delta(
                                        call_id=context.call_id,
                                        content=missing_suffix,
                                        parent_call_id=context.parent_call_id,
                                        root_call_id=context.root_call_id,
                                        metadata=context.metadata,
                                        seq=synthetic_seq,
                                    )
                            else:
                                content_buffer = final_response
                        tool_calls = event.content.get("tool_calls", []) or []
                        turn_reasoning = event.content.get("reasoning_summary") or ""
                        break
                    elif isinstance(event.content, str):
                        if getattr(event.metadata, "content_type", None) == "reasoning":
                            if reasoning_segment_start_seq is None:
                                reasoning_segment_start_seq = (
                                    event.seq if isinstance(event.seq, int) else context.next_seq()
                                )
                            yield event
                            continue
                        if not content_buffer:
                            content_segment_start_seq = event.seq
                        content_buffer += event.content
                        yield event
                elif event.type == EventType.ERROR:
                    error_message = (event.content or {}).get("error_message", "Unknown error")
                    error_type = (event.content or {}).get("error_type", "ChatError")
                    raise RuntimeError(f"{error_type}: {error_message}")

            if tool_calls:
                # Persist this turn's text segment to conversation_parts.
                # For sub-agents (parent_call_id is set), use call_id as parent so
                # the text appears inside the sub-agent container alongside tool calls.
                # For the root agent, parent_call_id is None (root-level).
                text_parent = context.call_id if context.parent_call_id else None
                await self._record_reasoning_segment_safe(
                    context=context,
                    parent_call_id=text_parent,
                    content=turn_reasoning,
                    seq=reasoning_segment_start_seq,
                    fallback_content_seq=content_segment_start_seq,
                    phase="pre-tool-reasoning",
                )
                if content_buffer:
                    await self._record_text_segment_safe(
                        context=context,
                        parent_call_id=text_parent,
                        content=content_buffer,
                        seq=content_segment_start_seq,
                        phase="pre-tool",
                    )

                # Use ToolExecutor for concurrent tool execution
                executor = ToolExecutor(
                    tool_manager=self.tool_manager,
                    sub_agents=self._sub_agents,
                    memory_manager=self.memory_manager,
                    agent_name=self.name,
                    agent_id=self._db_agent_id,
                )
                async for tool_event in executor.execute(
                    tool_calls=tool_calls,
                    context=context,
                    content=content_buffer,
                    reasoning_content=turn_reasoning,
                    model_override=model_override,
                    temperature_override=temperature_override,
                    max_tokens_override=max_tokens_override,
                    top_p_override=top_p_override,
                    frequency_penalty_override=frequency_penalty_override,
                    presence_penalty_override=presence_penalty_override,
                    reasoning_effort=reasoning_effort,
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
                        if (
                            event.type == EventType.START
                            and isinstance(event.content, dict)
                            and event.content.get("name") == "reflection"
                        ):
                            reflection_call_id = event.call_id
                        if (
                            event.type == EventType.END
                            and reflection_call_id
                            and event.call_id == reflection_call_id
                            and event.content
                            and isinstance(event.content.get("result"), dict)
                        ):
                            reflection_result = event.content["result"]

                    if isinstance(reflection_result, dict) and not reflection_result.get("adequate", True):
                        critique = reflection_result.get("critique", "")
                        if critique:
                            refinement_message = REFINEMENT_PROMPT.format(critique=critique)
                            context.conversation_history.append(
                                {
                                    "role": MessageRole.SYSTEM,
                                    "content": refinement_message,
                                }
                            )
                            if context.conversation_history_seq_map is not None:
                                context.conversation_history_seq_map.append(None)
                        continue

                # Persist this final text segment to conversation_parts
                text_parent = context.call_id if context.parent_call_id else None
                await self._record_reasoning_segment_safe(
                    context=context,
                    parent_call_id=text_parent,
                    content=turn_reasoning,
                    seq=reasoning_segment_start_seq,
                    fallback_content_seq=content_segment_start_seq,
                    phase="final_reasoning",
                )
                if content_buffer:
                    await self._record_text_segment_safe(
                        context=context,
                        parent_call_id=text_parent,
                        content=content_buffer,
                        seq=content_segment_start_seq,
                        phase="final",
                    )

                # Commit the assistant response to in-memory conversation history only after
                # it passes reflection (or reflection is disabled).
                context.conversation_history.append({"role": MessageRole.ASSISTANT, "content": content_buffer})
                if context.conversation_history_seq_map is not None:
                    context.conversation_history_seq_map.append(None)

                if isinstance(reflection_result, dict):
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
            forced_content_buffer = ""
            forced_content_segment_start_seq: int = 0
            forced_reasoning_segment_start_seq: int | None = None
            forced_tool_calls: list[dict[str, Any]] = []
            forced_turn_reasoning = ""
            async for event in self.chat(
                messages=context.conversation_history.copy(),
                context=context,
                model_override=model_override,
                temperature_override=temperature_override,
                max_tokens_override=max_tokens_override,
                top_p_override=top_p_override,
                frequency_penalty_override=frequency_penalty_override,
                presence_penalty_override=presence_penalty_override,
                reasoning_effort=reasoning_effort,
                selected_tools=[],
                request_context=request_context,
            ):
                if event.type == EventType.DELTA:
                    if isinstance(event.content, dict) and "tool_calls" in event.content:
                        final_response = event.content.get("final_response", "")
                        if isinstance(final_response, str) and final_response:
                            if not forced_content_buffer:
                                synthetic_seq = event.seq if isinstance(event.seq, int) else context.next_seq()
                                forced_content_buffer = final_response
                                forced_content_segment_start_seq = synthetic_seq
                                yield Event.delta(
                                    call_id=context.call_id,
                                    content=final_response,
                                    parent_call_id=context.parent_call_id,
                                    root_call_id=context.root_call_id,
                                    metadata=context.metadata,
                                    seq=synthetic_seq,
                                )
                            elif final_response.startswith(forced_content_buffer):
                                missing_suffix = final_response[len(forced_content_buffer) :]
                                if missing_suffix:
                                    synthetic_seq = event.seq if isinstance(event.seq, int) else context.next_seq()
                                    forced_content_buffer = final_response
                                    yield Event.delta(
                                        call_id=context.call_id,
                                        content=missing_suffix,
                                        parent_call_id=context.parent_call_id,
                                        root_call_id=context.root_call_id,
                                        metadata=context.metadata,
                                        seq=synthetic_seq,
                                    )
                            else:
                                logger.warning(
                                    "Forced no-tools final_response diverged from streamed content; "
                                    "preserving streamed buffer to keep rendered and persisted text consistent."
                                )
                        forced_tool_calls = event.content.get("tool_calls", []) or []
                        forced_turn_reasoning = event.content.get("reasoning_summary") or ""
                        break
                    elif isinstance(event.content, str):
                        if getattr(event.metadata, "content_type", None) == "reasoning":
                            if forced_reasoning_segment_start_seq is None:
                                forced_reasoning_segment_start_seq = (
                                    event.seq if isinstance(event.seq, int) else context.next_seq()
                                )
                            yield event
                            continue
                        if not forced_content_buffer:
                            forced_content_segment_start_seq = (
                                event.seq if isinstance(event.seq, int) else context.next_seq()
                            )
                        forced_content_buffer += event.content
                        yield event
                elif event.type == EventType.ERROR:
                    error_message = (event.content or {}).get("error_message", "Unknown error")
                    error_type = (event.content or {}).get("error_type", "ChatError")
                    raise RuntimeError(f"{error_type}: {error_message}")

            if forced_tool_calls:
                raise RuntimeError("Invariant violation: forced no-tools turn returned tool calls.")

            if not forced_content_buffer:
                raise ValueError(f"Maximum conversation turns ({max_turns}) reached")

            text_parent = context.call_id if context.parent_call_id else None
            await self._record_reasoning_segment_safe(
                context=context,
                parent_call_id=text_parent,
                content=forced_turn_reasoning,
                seq=forced_reasoning_segment_start_seq,
                fallback_content_seq=forced_content_segment_start_seq,
                phase="final_no_tools_reasoning",
            )
            await self._record_text_segment_safe(
                context=context,
                parent_call_id=text_parent,
                content=forced_content_buffer,
                seq=forced_content_segment_start_seq,
                phase="final_no_tools",
            )
            context.conversation_history.append({"role": MessageRole.ASSISTANT, "content": forced_content_buffer})
            if context.conversation_history_seq_map is not None:
                context.conversation_history_seq_map.append(None)
            completed = True
        if context.conversation_id:
            metrics = ExecutionMetrics(
                duration=time.perf_counter() - execution_start,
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
            try:
                await ExecutionService.log_execution_metrics(
                    call_id=context.call_id,
                    conversation_id=context.conversation_id,
                    execution_type=ExecutionType.AGENT,
                    metrics=metrics,
                )
            except Exception as e:
                logger.error(
                    "log_execution_metrics failed for completed agent call: %s | call=%s conversation=%s",
                    e,
                    context.call_id,
                    context.conversation_id,
                    exc_info=True,
                )

    def to_dict(self) -> dict[str, Any]:
        """Convert agent to dictionary."""
        return {
            **super().to_dict(),
            "tool_count": len(self.list_tools()),
            "sub_agent_count": len(self.list_sub_agents()),
            "knowledge_base_count": len(self.list_knowledge_bases()),
            "capabilities": self.get_capabilities(),
            "llm_config": self.config.llm_config,
            "system_prompt": self.system_prompt,
        }
