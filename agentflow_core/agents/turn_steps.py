"""Replaceable steps of one agent turn.

An agent turn makes one model call, then either dispatches the tool calls the
model asked for or writes the final answer to the conversation transcript.
``TurnSteps`` names those three steps so code outside ``Agent`` can observe or
replace them without patching the agent's private methods:

* ``model_turn``: the streamed model call for one turn.
* ``tool_calls``: running the tool calls a turn returned.
* ``final_transcript``: writing the final answer's reasoning and text segments.

Pass an instance to the agent constructor: ``Agent(..., turn_steps=MySteps())``.
Each method receives a request describing the step and ``default``, the
agent's built-in implementation. The base class calls ``default`` unchanged,
so an agent built without ``turn_steps`` behaves exactly as before. An override
can call ``default`` to observe the step, or return its own result to replace
it. Everything around the steps stays with the agent: retries, guardrails,
turn budgets, trace phases, and the in-memory conversation history.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeAlias

from agentflow_core.agents._models import ChatTurnResult, RuntimeContextInvariants
from agentflow_core.models.call_overrides import LLMCallOverrides

if TYPE_CHECKING:
    from agentflow_core.execution.runtime_context import RuntimeContext
    from agentflow_core.llm.tenant_resolution import ResolvedTenantModel
    from agentflow_core.models.executable import Event, ExecutionContext

__all__ = [
    "ChatTurnResult",
    "FinalTranscriptRequest",
    "LLMCallOverrides",
    "ModelTurnRequest",
    "ModelTurnStream",
    "RuntimeContextInvariants",
    "ToolCallsRequest",
    "TurnSteps",
]

ModelTurnStream: TypeAlias = AsyncGenerator[tuple["Event | None", ChatTurnResult | None], None]
"""What one model turn yields.

``(event, None)`` for each event to forward to the caller while the model
streams, then exactly one final ``(None, ChatTurnResult)`` with the turn's
accumulated content, reasoning and tool calls. It is an async generator: the
agent closes it with ``aclose()`` when it stops reading.
"""


@dataclass(frozen=True, kw_only=True)
class ModelTurnRequest:
    """Everything the agent hands to one model call."""

    context: ExecutionContext
    params: LLMCallOverrides | None = None
    selected_tools: list[str] | None = None
    request_context: RuntimeContext | None = None
    system_messages: list[dict[str, Any]] | None = None
    tools: list[dict[str, Any]] | None = None
    injection_invariants: RuntimeContextInvariants | None = None
    allowed_artifact_types: frozenset[str] = frozenset()
    resolved_tenant_model: ResolvedTenantModel | None = None
    durable_stream: bool = True
    context_usage_snapshot_tasks: list[asyncio.Task[Any]] | None = field(default=None, compare=False)


@dataclass(frozen=True, kw_only=True)
class ToolCallsRequest:
    """A turn whose model response asked for tools.

    ``turn_result.tool_calls`` holds the calls to run. The step yields the
    events the calls produce and appends their results to
    ``context.conversation_history``.
    """

    context: ExecutionContext
    turn_result: ChatTurnResult


@dataclass(frozen=True, kw_only=True)
class FinalTranscriptRequest:
    """A final answer about to be written to the conversation transcript.

    ``phase_text`` is ``"final"`` for an ordinary final answer and
    ``"final_no_tools"`` for the forced wrap-up after the turn budget ran out.
    The agent adds the answer to ``context.conversation_history`` itself, after
    this step succeeds.
    """

    context: ExecutionContext
    turn_result: ChatTurnResult
    phase_text: str
    phase_reasoning: str


class TurnSteps:
    """The replaceable steps of an agent turn. Subclass and override what you need."""

    def model_turn(
        self,
        request: ModelTurnRequest,
        default: Callable[[ModelTurnRequest], ModelTurnStream],
    ) -> ModelTurnStream:
        """Run one model call and stream its events, ending with the ``ChatTurnResult``."""
        return default(request)

    def tool_calls(
        self,
        request: ToolCallsRequest,
        default: Callable[[ToolCallsRequest], AsyncIterator[Event]],
    ) -> AsyncIterator[Event]:
        """Run the turn's tool calls and stream the events they produce."""
        return default(request)

    def final_transcript(
        self,
        request: FinalTranscriptRequest,
        default: Callable[[FinalTranscriptRequest], Awaitable[None]],
    ) -> Awaitable[None]:
        """Write the final answer's reasoning and text segments. Raise to fail the turn."""
        return default(request)
