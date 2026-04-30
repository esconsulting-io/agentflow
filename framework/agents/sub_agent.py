"""
SubAgent: a full Agent that exposes a tool-calling schema so parent agents
can delegate to it. Has its own tools, its own prompt, its own memory scope.
The parent invokes via ``message`` (natural language) — business arguments
belong inside the sub-agent's own tool calls, not on the delegation
interface. Set ``blocking=False`` at the call site to run in the background
(result routes back through the batch processor + outbox).

Inherits Agent's ``run()`` / ``_do()`` loop; differs by:
- ``role = ExecutionType.SUB_AGENT`` (dispatch discriminator)
- 4-field ``args_schema`` (``message``, ``model``, ``temperature``, ``blocking``)
- ``execute_as_tool()`` adapter that unpacks those fields and calls ``run()``
- ``parent_agent_id`` for multi-agent attribution
"""

import asyncio
from collections.abc import AsyncIterator
from functools import cached_property
from typing import Any
import uuid

from pydantic import BaseModel, ConfigDict, Field, create_model

from framework.agents.agent import Agent
from framework.llm.model_registry import get_supported_model_ids
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import ExecutionType
from framework.models.executable import Event, ExecutionContext
from framework.utils.kwargs_utils import build_call_id
from framework.utils.serialization import safe_json_loads

logger = get_logger()


class SubAgent(Agent):
    """Sub-agent callable as a tool by parent agents."""

    _default_icon = "users"

    # Display-surface parity with ``Tool`` so ``ToolManager._tool_to_api_dict``
    # (and the ``"internal"`` formatter) can use direct attribute access on
    # any entry in the unified tool registry instead of ``getattr(tool, X,
    # None)`` fallbacks. These are the Tool-specific UI fields that have no
    # SubAgent analogue; expose them as ``None`` where the field's type is
    # nullable downstream, or as an empty collection where it isn't.
    # ``label`` already lives on ``Executable``.
    group: str | None = None
    icon_variant: str | None = None
    icon_color: str | None = None
    animation_type: str | None = None

    def __init__(
        self,
        name: str | None = None,
        description: str | None = None,
        icon: str | None = None,
        parent_agent_id: str | None = None,
        **config_overrides,
    ):
        """Initialize the SubAgent."""
        super().__init__(name=name, description=description, icon=icon, **config_overrides)
        self._id = str(uuid.uuid4())
        self.parent_agent_id = parent_agent_id
        # ``tool.tags`` is contractually ``list[str]`` on every tool-registry
        # entry (Tool sets ``self.tags = tags or []`` in its __init__).
        # Mirror that on SubAgent so consumers like ``ToolInfo(tags=...)``
        # don't have to coerce None → [] at every call site.
        self.tags: list[str] = []
        # Part of the tool-protocol surface: ToolManager reads approval_config
        # via getattr (on Tool this is a constructor arg; on SubAgent the
        # @sub_agent decorator stores it as a class attribute).
        self.approval_config = getattr(type(self), "_approval_config", None)

    @property
    def id(self) -> str:
        """Get the unique identifier for this sub-agent."""
        return self._id

    @property
    def role(self) -> ExecutionType:
        """Sub-agents have SUB_AGENT role."""
        return ExecutionType.SUB_AGENT

    @cached_property
    def args_schema(self) -> type[BaseModel]:
        """Pydantic schema for tool calling — rejects unknown fields.

        Exposed as ``args_schema`` so ``SubAgent`` satisfies the same
        tool-protocol surface as ``Tool`` and can be stored directly in
        ``ToolManager`` (no fake-Tool wrapper).
        """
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
                str | None,
                Field(
                    default=None,
                    description="Override the default LLM model for this sub-agent call.",
                ),
            ),
            "temperature": (
                float | None,
                Field(
                    default=None,
                    ge=0.0,
                    le=2.0,
                    description="Override the default temperature for this sub-agent call (value between 0.0 and 2.0).",
                ),
            ),
            "blocking": (
                bool,
                Field(
                    default=True,
                    description=(
                        "Whether to wait for the sub-agent result in the current turn. Set false to run in background."
                    ),
                ),
            ),
        }
        return create_model(schema_model_name, __config__=ConfigDict(extra="forbid"), **fields)

    @cached_property
    def input_schema_openai(self) -> dict[str, Any]:
        """OpenAI JSON-schema parameters block — same surface as ``Tool``."""
        schema_dict = self.args_schema.model_json_schema()
        properties = schema_dict.get("properties", {})
        for prop_def in properties.values():
            prop_def.pop("title", None)
        return {
            "type": "object",
            "properties": properties,
            "required": schema_dict.get("required", []),
        }

    def get_tool_definition(self) -> dict[str, Any]:
        """Return OpenAI function calling format. API verified: openai v1.x"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description or f"Sub-agent: {self.name}",
                "parameters": self.input_schema_openai,
            },
        }

    async def execute_as_tool(
        self,
        message: str,
        conversation_id: str | None = None,
        model: str | None = None,
        temperature: float | None = None,
        blocking: bool = True,
        reasoning_effort: str | None = None,
        parent_call_id: str | None = None,
        message_id: str | None = None,
        conversation_history: list[dict[str, Any]] | None = None,
        call_id: str | None = None,
        root_call_id: str | None = None,
        stream: bool = True,
        verbose: bool = False,
        cancellation_token: asyncio.Event | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        request_context: dict[str, Any] | None = None,
        initial_seq: int | None = None,
        depth: int = 0,
        **kwargs,
    ) -> AsyncIterator[Event]:
        """Execute as a tool and yield events.

        Args:
            call_id: When called from a tool wrapper, use the wrapper's call_id
                     so nested tool calls have the correct parent.
            cancellation_token: Parent's cancellation token. Forwarded so a
                ``cancel_call`` on the root propagates into this sub-agent's
                ``_do`` loop (between turns, LLM chunks, tool dispatches).
                Without this, invoking a sub-agent from inside a tool (e.g.
                the ``jedi_council`` tool dispatching ``JediAgent``) registers
                a fresh token under the sub-agent's own ``call_id`` and the
                parent's cancel signal never reaches it.
        """
        if model is not None:
            supported_models = set(get_supported_model_ids())
            if model not in supported_models:
                raise ValueError(f"Unsupported model override '{model}'. Supported models: {sorted(supported_models)}")
        if call_id is None:
            call_id = build_call_id("sub_agent")
        run_kwargs = {
            "input": message,
            "call_id": call_id,
            "parent_call_id": parent_call_id,
            "root_call_id": root_call_id or call_id,
            "stream": stream,
            "verbose": verbose,
            "conversation_id": conversation_id,
            "message_id": message_id,
            "conversation_history": conversation_history,
            "initial_seq": initial_seq,
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "top_p": top_p,
            "frequency_penalty": frequency_penalty,
            "presence_penalty": presence_penalty,
            "reasoning_effort": reasoning_effort,
            "request_context": request_context,
            "blocking": blocking,
            "cancellation_token": cancellation_token,
            "depth": depth,
            **kwargs,
        }
        async for event in self.run(**run_kwargs):
            yield event

    async def _do(self, input: str, context: ExecutionContext, **kwargs) -> AsyncIterator[Event]:
        """Override Agent._do to handle JSON input."""
        args = safe_json_loads(input, fallback=None, context="sub_agent_input")
        message = args.get("message", "") if isinstance(args, dict) else input

        async for event in super()._do(message, context, **kwargs):
            yield event

    def to_dict(self) -> dict[str, Any]:
        """Convert sub-agent to dictionary."""
        return {
            **super().to_dict(),
            "id": self.id,
            "parent_agent_id": self.parent_agent_id,
            "tool_definition": self.get_tool_definition(),
            "sub_agent_type": "sub_agent",
        }
