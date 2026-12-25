"""Agent turn steps for tests: script the model call, skip transcript writes, record what each step received.

Pass an instance through the public seam, ``Agent(..., turn_steps=steps)``, instead of patching the agent's private
per-turn methods. Steps left unscripted run the agent's built-in implementation, except the final transcript write,
which is recorded and skipped unless ``write_transcripts=True``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable

from agentflow_core.agents.turn_steps import (
    ChatTurnResult,
    FinalTranscriptRequest,
    ModelTurnRequest,
    ModelTurnStream,
    ToolCallsRequest,
    TurnSteps,
)
from agentflow_core.models.executable import Event

ModelTurn = Callable[[ModelTurnRequest], ModelTurnStream]
ToolCalls = Callable[[ToolCallsRequest], AsyncIterator[Event]]


class ScriptedTurnSteps(TurnSteps):
    """``model_turn_script`` and ``tool_calls_script`` replace those steps when set; ``None`` runs the agent's own."""

    def __init__(
        self,
        *,
        model_turn: ModelTurn | None = None,
        tool_calls: ToolCalls | None = None,
        write_transcripts: bool = False,
    ) -> None:
        self.model_turn_script = model_turn
        self.tool_calls_script = tool_calls
        self._write_transcripts = write_transcripts
        self.model_requests: list[ModelTurnRequest] = []
        self.tool_call_requests: list[ToolCallsRequest] = []
        self.final_transcripts: list[FinalTranscriptRequest] = []

    def model_turn(self, request: ModelTurnRequest, default: ModelTurn) -> ModelTurnStream:
        self.model_requests.append(request)
        return (self.model_turn_script or default)(request)

    def tool_calls(self, request: ToolCallsRequest, default: ToolCalls) -> AsyncIterator[Event]:
        self.tool_call_requests.append(request)
        return (self.tool_calls_script or default)(request)

    def final_transcript(
        self,
        request: FinalTranscriptRequest,
        default: Callable[[FinalTranscriptRequest], Awaitable[None]],
    ) -> Awaitable[None]:
        self.final_transcripts.append(request)
        return default(request) if self._write_transcripts else _skip()

    @property
    def final_phases(self) -> list[str]:
        """``phase_text`` of every final answer the agent tried to write, in order."""
        return [request.phase_text for request in self.final_transcripts]

    @property
    def final_records(self) -> list[tuple[str, str]]:
        """``(phase_text, content)`` of every final answer the agent tried to write, in order."""
        return [(request.phase_text, request.turn_result.content) for request in self.final_transcripts]

    @property
    def forced_final_requests(self) -> list[ModelTurnRequest]:
        """Model calls made with tools forbidden, as the forced wrap-up after the turn budget does."""
        return [request for request in self.model_requests if request.params and request.params.tool_choice == "none"]


async def _skip() -> None:
    return None


def answering(content: str, *, reasoning: str = "") -> ModelTurn:
    """A model turn that answers ``content`` (and ``reasoning``, when given) with no tool calls."""

    async def _turn(request: ModelTurnRequest) -> ModelTurnStream:
        context = request.context
        yield (
            None,
            ChatTurnResult(
                content=content,
                tool_calls=[],
                reasoning=reasoning,
                content_start_seq=context.next_seq(),
                reasoning_start_seq=context.next_seq() if reasoning else None,
            ),
        )

    return _turn


def answering_in_order(*results: ChatTurnResult) -> ModelTurn:
    """A model turn that returns ``results`` one per call."""
    remaining = list(results)

    async def _turn(_request: ModelTurnRequest) -> ModelTurnStream:
        yield None, remaining.pop(0)

    return _turn


async def no_tool_calls(_request: ToolCallsRequest) -> AsyncIterator[Event]:
    """A tool step that runs nothing and produces no events."""
    return
    yield
