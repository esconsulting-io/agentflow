"""
SubAgent class - agents that can be called as tools by master agents.

Sub-agents maintain their own state, inherit context from parent, and follow Executable protocol.
"""
import json
import uuid
from collections.abc import AsyncIterator
from functools import cached_property
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, create_model

from framework.agents.agent import Agent
from framework.logging.enhanced_logger import get_logger
from framework.llm.model_registry import get_supported_model_ids
from framework.models.enums import ExecutionType
from framework.models.executable import Event, ExecutionContext
from framework.utils.kwargs_utils import build_call_id
from framework.utils.serialization import safe_json_loads

logger = get_logger()


class SubAgent(Agent):
    """Sub-agent callable as a tool by master agents."""
    _default_icon = "users"

    def __init__(self, name: str | None = None, description: str | None = None,
                 icon: str | None = None, master_agent_name: str | None = None, **config_overrides):
        """Initialize the SubAgent."""
        super().__init__(name=name, description=description, icon=icon, **config_overrides)
        self._id = str(uuid.uuid4())
        self.master_agent_name = master_agent_name
        self._registration_metadata: dict[str, Any] | None = None
        self._prompt_context_loaded = False
        if not hasattr(self.__class__, "_agent_config"):
            self._auto_configure_as_tool()

    async def _load_prompt_context(self) -> None:
        """Load prompt context (user, salesforce, etc.) for system prompts."""
        if not self._prompt_context_loaded:
            try:
                from framework.context import context
                await context.load_async()
            except ImportError:
                # Optional dependency in some deployments.
                logger.debug("framework.context not available; skipping prompt context load")
            except Exception as e:
                logger.debug(f"Failed to load prompt context: {e}")
            self._prompt_context_loaded = True

    def _auto_configure_as_tool(self) -> None:
        """Auto-configure undecorated SubAgent instances as tools."""
        self._agent_config = {
            "name": self.name,
            "description": self.description or f"Sub-agent: {self.name}",
            "agent_type": "sub_agent",
            "auto_configured": True,
        }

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
        return self._create_tool_schema

    @cached_property
    def _create_tool_schema(self) -> type[BaseModel]:
        """Create tool schema for this sub-agent."""
        schema_model_name = f"{self.name.replace(' ', '_')}ToolInputModel"
        fields = {
            "message": (
                str,
                Field(
                    ...,
                    description="The specific task, request, or question to delegate to this specialized agent.",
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
            "reasoning_effort": (
                Optional[Literal["minimal", "low", "medium", "high"]],
                Field(
                    default=None,
                    description="Override reasoning effort for this sub-agent call. Use 'minimal' for fast responses, 'high' for complex reasoning tasks.",
                ),
            ),
        }
        # Hard-break on unknown keys (e.g., legacy 'additional_context')
        return create_model(schema_model_name, __config__=ConfigDict(extra="forbid"), **fields)

    def get_tool_definition(self) -> dict[str, Any]:
        """Return OpenAI function calling format. API verified: openai v1.x"""
        try:
            schema_dict = self.tool_schema.model_json_schema()
            properties = schema_dict.get("properties", {})
            for prop_def in properties.values():
                prop_def.pop("title", None)
            return {
                "type": "function",
                "function": {
                    "name": self.name,
                    "description": self.description or f"Sub-agent: {self.name}",
                    "parameters": {
                        "type": "object",
                        "properties": properties,
                        "required": schema_dict.get("required", []),
                    },
                },
            }
        except Exception as e:
            logger.error(f"Failed to generate tool definition for '{self.name}': {e}")
            return {
                "type": "function",
                "function": {
                    "name": self.name,
                    "description": self.description or f"Sub-agent: {self.name}",
                    "parameters": {
                        "type": "object",
                        "properties": {"message": {"type": "string", "description": "Message to send"}},
                        "required": ["message"],
                    },
                },
            }

    async def execute_as_tool(self, message: str, conversation_id: str | None = None,
                              model: str | None = None, temperature: float | None = None, reasoning_effort: str | None = None,
                              parent_call_id: str | None = None, message_id: str | None = None,
                              conversation_history: list[dict[str, Any]] | None = None,
                              reset_conversation_history: bool | None = None,
                              call_id: str | None = None, **kwargs) -> AsyncIterator[Event]:
        """Execute as a tool and yield events.
        
        Args:
            call_id: The call_id to use. When called from a tool wrapper, this should
                     be the wrapper's call_id so nested tool calls have correct parent.
        """
        if 'selected_tools' not in kwargs or kwargs['selected_tools'] is None:
            kwargs['selected_tools'] = ['all']
        if model is not None:
            supported_models = set(get_supported_model_ids())
            if model not in supported_models:
                raise ValueError(
                    f"Unsupported model override '{model}'. "
                    f"Supported models: {sorted(supported_models)}"
                )
        # Use provided call_id (from wrapper) or generate one as fallback
        if call_id is None:
            call_id = build_call_id("sub_agent")
        request = message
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
            model_override=model,
            temperature_override=temperature,
            reasoning_effort=reasoning_effort,
            reset_conversation_history=reset_conversation_history,
        ):
            yield event

    def register_with_master_agent(self, master_agent_name: str) -> None:
        """Register this sub-agent with a master agent."""
        self.master_agent_name = master_agent_name
        self._registration_metadata = {
            "registration_type": "sub_agent",
            "sub_agent_class": self.__class__,
            "target_master_agent_name": master_agent_name,
            "agent_config": self.config.model_dump(),
            "schema_class": self.tool_schema,
            "tool_definition": self.get_tool_definition(),
        }

    def get_registration_metadata(self) -> dict[str, Any] | None:
        """Get the registration metadata for this sub-agent."""
        return self._registration_metadata

    async def _do(self, input: str, context: ExecutionContext, **kwargs) -> AsyncIterator[Event]:
        """Override Agent._do to handle JSON input and conversation store."""
        await self._load_prompt_context()
        # NOTE: Sub-agent threaded memory persistence has been intentionally disabled.
        # We rely on `tool_calls` for deterministic UI reconstruction and do not persist
        # per-sub-agent conversation history across refresh/restart.
        kwargs.pop("reset_conversation_history", None)

        message = input
        if isinstance(input, str):
            args = safe_json_loads(input, fallback=None, context="sub_agent_input")
            if isinstance(args, dict):
                if "additional_context" in args:
                    raise ValueError(
                        "Sub-agent calls no longer support 'additional_context'. "
                        "Include any context inside the 'message' field instead."
                    )
                message = args.get("message", "")

        async for event in super()._do(message, context, **kwargs):
            yield event

    def to_dict(self) -> dict[str, Any]:
        """Convert sub-agent to dictionary."""
        try:
            tool_definition = self.get_tool_definition()
        except Exception:
            tool_definition = {}
        return {
            **super().to_dict(),
            "id": self.id,
            "master_agent_name": self.master_agent_name,
            "tool_definition": tool_definition,
            "registration_metadata": self._registration_metadata or {},
            "sub_agent_type": "sub_agent",
        }
