import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import re
from unittest.mock import AsyncMock

from litellm.exceptions import APIError
import pytest

from agentflow_core.agents.turn_diagnostics import _trace_diagnostic_phase_events
from agentflow_core.app.conversations.timeline_service import TimelineBuilder, _execution_error_content
from agentflow_core.database.base import ConversationPartData
from agentflow_core.exceptions import ToolError, ToolExecutionError
from agentflow_core.execution import executable as executable_module
from agentflow_core.execution.background_errors import BackgroundTurnDeferred
from agentflow_core.execution.executable import Executable
from agentflow_core.execution.trace_phases import TracePhase, completed_phase_events
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.live_content import TOOL_PROGRESS_CONTENT_TYPE
from agentflow_core.llm.litellm_service import LLMProtocolError
from agentflow_core.models.events import get_end_event_result
from agentflow_core.models.executable import (
    RESULT_SEGMENT_BOUNDARY_KEY,
    RESULT_SEGMENT_DISCARD_KEY,
    Event,
    EventMetadata,
    EventType,
    ExecutionContext,
    ExecutionMetrics,
)
from agentflow_core.streaming import event_json
from agentflow_core.streaming.event_collection import collect_events_to_json, visible_text_delta
from agentflow_core.streaming.event_json import event_to_base_dict, event_to_public_dict
from agentflow_core.tools.runtime_context import build_tool_runtime_context


@pytest.mark.parametrize("category", [None, "internal_error", "unexpected_category", "provider_unknown", []])
def test_public_error_projection_keeps_diagnostics_private_for_agent_feedback(category):
    event = Event.error(
        call_id="tool_failure",
        root_call_id="root_failure",
        error_type="RuntimeError",
        error_message="upstream database secret.internal failed",
        details={"traceback": "private diagnostic"},
    )

    if category is not None:
        event.content["error_category"] = category
    public = event_to_public_dict(event)

    assert public["content"] == {
        "code": "internal_error",
        "message": "We couldn't complete your request. Please try again.",
        "error_type": "RuntimeError",
        "error_message": "We couldn't complete your request. Please try again.",
        "error_category": "internal_error",
        "error_source": "agentflow",
        "retryable": True,
        "request_id": "root_failure",
    }
    assert event.content["error_message"] == "upstream database secret.internal failed"
    assert event.content["details"] == {"traceback": "private diagnostic"}


@pytest.mark.parametrize(
    ("error_type", "category"),
    [
        ("APIError", "provider_rate_limit"),
        ("ToolError", "tool_failure"),
        ("APIConnectionError", "network"),
        ("LLMProtocolError", "stream_parse"),
    ],
)
def test_public_projection_preserves_classification_without_private_diagnostics(error_type, category):
    message = (
        "private tool database diagnostic" if category == "tool_failure" else "Please try again. api_key=private-key"
    )
    event = Event.error(call_id="provider_failure", error_type=error_type, error_message=message)
    event.content.update(
        error_category=category,
        error_source="provider" if category == "provider_rate_limit" else "tool",
        retryable=True,
        provider="example-provider",
        model="example-model",
        retry_after_seconds=30,
        tool_name="lookup",
        details={"traceback": "private diagnostic"},
        inputs={"query": "private tool input"},
        internal_debug={"host": "private.internal"},
    )

    pages = [
        {
            "url": f"https://example.com/{index}",
            "error_type": "HTTP_ERROR",
            "is_retryable": False,
            "api_key": "private-key",
        }
        for index in range(3)
    ]
    if category == "tool_failure":
        diagnostic = ToolError(message, tool_name="lookup", details={"pages": pages}, inputs={"private": "input"})
        event.content["error_info"] = diagnostic.to_error_info().model_dump(exclude_none=True)
        event.content["executable"] = {"class": "private.Implementation"}
        event.content["trace"] = "private trace"
    public = event_to_public_dict(event)["content"]
    expected = {
        "error_type": error_type,
        "error_message": (
            "The tool couldn't complete the request. Please try again."
            if category == "tool_failure"
            else "Please try again. api_key=[REDACTED]"
        ),
        "error_category": category,
        "error_source": "provider" if category == "provider_rate_limit" else "tool",
        "retryable": True,
        "provider": "example-provider",
        "model": "example-model",
        "retry_after_seconds": 30,
        "tool_name": "lookup",
    }
    expected.update(code=category, message=expected["error_message"])
    if category == "tool_failure":
        expected["error_info"] = {
            "tool_name": "lookup",
            "details": {
                "pages": [{**page, "api_key": "[REDACTED]"} for page in pages],
            },
        }
        assert _execution_error_content({"error_message": message}, event.content) == expected
        legacy = {**event.content, "error_info": {"tool_name": "lookup", "details": {"pages": "old truncated value"}}}
        assert (
            event_to_public_dict(Event(type=EventType.ERROR, call_id="legacy", content=legacy))["content"][
                "error_info"
            ]["details"]["pages"]
            == "old truncated value"
        )
        assert (
            _execution_error_content({"error_message": message}, legacy)["error_info"]["details"]["pages"]
            == "old truncated value"
        )
    assert public == expected
    assert _execution_error_content({"error_message": message}, event.content) == expected
    assert event.content["details"] == {"traceback": "private diagnostic"}
    assert event.content["inputs"] == {"query": "private tool input"}
    assert event.content["error_message"] == message


@pytest.mark.parametrize(
    ("error_type", "reason", "resume_safe"),
    [
        ("MCP_AUTH_REQUIRED", "missing_credential", True),
        ("MCP_REAUTH_REQUIRED", "reauth_required", False),
        ("MCP_REAUTH_REQUIRED", "reauth_required", True),
    ],
)
def test_public_mcp_auth_error_exposes_only_validated_connection_details(error_type, reason, resume_safe):
    details = {
        "auth_type": "oauth",
        "credential_scope": "user",
        "reason": reason,
        "resume_safe": resume_safe,
        "server_id": "123e4567-e89b-12d3-a456-426614174000",
        "server_name": "Linear api_key=server-secret",
        "provider_token": "provider-secret",
        "inputs": {"api_key": "input-secret"},
        "internal_debug": "private diagnostic",
    }
    event = Event.error(
        call_id="mcp-auth-call",
        root_call_id="mcp-auth-root",
        error_type=error_type,
        error_message="Connect Linear to continue; token=message-secret",
        details=details,
    )

    public = event_to_public_dict(event)
    content = public["content"]

    assert content["error_type"] == error_type
    assert content["error_category"] == "tool_auth"
    assert content["request_id"] == "mcp-auth-root"
    assert content["details"] == {
        "auth_type": "oauth",
        "credential_scope": "user",
        "reason": reason,
        "resume_safe": resume_safe,
        "server_id": "123e4567-e89b-12d3-a456-426614174000",
        "server_name": "Linear api_key=[REDACTED]",
    }
    serialized = json.dumps(public)
    for private_value in (
        "provider-secret",
        "input-secret",
        "private diagnostic",
        "message-secret",
        "server-secret",
    ):
        assert private_value not in serialized


@pytest.mark.parametrize(
    ("error_type", "overrides"),
    [
        ("RuntimeError", {}),
        ("MCP_INTERACTIVE_AUTH_REQUIRED", {}),
        ("MCP_AUTH_REQUIRED", {"credential_scope": "tenant"}),
        ("MCP_AUTH_REQUIRED", {"reason": []}),
        ("MCP_AUTH_REQUIRED", {"resume_safe": "true"}),
        ("MCP_AUTH_REQUIRED", {"auth_type": "static_headers"}),
        ("MCP_AUTH_REQUIRED", {"server_id": 123}),
    ],
)
def test_public_projection_withholds_unrecognized_or_malformed_mcp_details(error_type, overrides):
    details = {
        "auth_type": "oauth",
        "credential_scope": "user",
        "reason": "missing_credential",
        "resume_safe": True,
        "server_id": "123e4567-e89b-12d3-a456-426614174000",
        "server_name": "Linear",
        **overrides,
    }
    event = Event.error(
        call_id="mcp-auth-call",
        error_type=error_type,
        error_message="A credential is required",
        details=details,
    )

    assert "details" not in event_to_public_dict(event)["content"]


def test_event_rejects_non_event_type() -> None:
    with pytest.raises(TypeError, match="Event.type must be an EventType"):
        Event(
            type=EventType.APPROVAL_REQUIRED.value,  # type: ignore[arg-type]
            call_id="call-1",
            content={"id": "approval-1"},
        )


@pytest.mark.parametrize(
    ("event_type", "content"),
    [
        (EventType.APPROVAL_REQUIRED, None),
        (EventType.APPROVAL_APPROVED, {}),
        (EventType.APPROVAL_ESCALATED, {"request_id": "approval-1"}),
        (EventType.APPROVAL_PENDING, None),
        (EventType.QUESTION_REQUIRED, {"request_id": "question-1"}),
        (EventType.QUESTION_ANSWERED, {"id": ""}),
        (EventType.QUESTION_TIMEOUT, {"id": " question-1 "}),
    ],
)
def test_user_interaction_event_requires_canonical_request_id(
    event_type: EventType,
    content: object,
) -> None:
    expected_error = TypeError if content is None else ValueError
    with pytest.raises(expected_error):
        Event(type=event_type, call_id="call-1", content=content)


class _SimpleTool(Executable):
    _role = ExecutionType.TOOL

    async def _do(self, _input: str, context: ExecutionContext, **_kwargs) -> AsyncIterator[Event]:
        yield Event.delta(
            call_id=context.call_id,
            content="ok",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=EventMetadata(content_type="reasoning", additional_data={"custom": "yes"}),
            seq=context.next_seq(),
        )


class _SimpleAgent(Executable):
    _role = ExecutionType.AGENT

    async def _do(self, _input: str, context: ExecutionContext, **_kwargs) -> AsyncIterator[Event]:
        yield Event.delta(
            call_id=context.call_id,
            content="ok",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            seq=context.next_seq(),
        )


class _SimpleSubAgent(_SimpleAgent):
    _role = ExecutionType.SUB_AGENT


class _DeferredAgent(_SimpleAgent):
    async def _do(self, _input: str, _context: ExecutionContext, **_kwargs) -> AsyncIterator[Event]:
        raise BackgroundTurnDeferred("Foreground input takes priority")
        yield  # pragma: no cover


@pytest.mark.asyncio
async def test_background_deferral_does_not_emit_or_persist_a_terminal_response(monkeypatch):
    terminal_outbox = AsyncMock()
    monkeypatch.setattr("agentflow_core.outbox_service.enqueue_outbox", terminal_outbox)
    agent = _DeferredAgent(name="deferred")
    events = []

    with pytest.raises(BackgroundTurnDeferred):
        async for event in agent.run("Continue", call_id="deferred_call", conversation_id="conv_deferred"):
            events.append(event)

    assert not any(event.type in {EventType.ERROR, EventType.END} for event in events)
    terminal_outbox.assert_not_awaited()
    assert agent.error_count == 0


class _ControlledSubAgent(_SimpleSubAgent):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def _do(self, input: str, context: ExecutionContext, **kwargs) -> AsyncIterator[Event]:
        self.entered.set()
        await self.release.wait()
        async for event in super()._do(input, context, **kwargs):
            yield event


class _FailingSubAgent(_SimpleSubAgent):
    async def _do(self, _input: str, _context: ExecutionContext, **_kwargs) -> AsyncIterator[Event]:
        raise RuntimeError("sub-agent failed before emitting an event")
        yield  # pragma: no cover


class _CancelledSubAgent(_SimpleSubAgent):
    async def _do(self, _input: str, _context: ExecutionContext, **_kwargs) -> AsyncIterator[Event]:
        raise asyncio.CancelledError
        yield  # pragma: no cover


class _NestedTracePhaseTool(Executable):
    _role = ExecutionType.TOOL

    async def _do(self, _input: str, context: ExecutionContext, **_kwargs) -> AsyncIterator[Event]:
        yield Event.start(
            call_id="hidden_nested_lifecycle",
            name="hidden_nested_lifecycle",
            role=ExecutionType.TOOL,
            input={},
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            seq=context.next_seq(),
        )
        phase = TracePhase.start(context, "inner_phase", "Inner phase")
        yield phase.start_event()
        yield phase.end_event(context)


def _text_turn_events(context: ExecutionContext, chunks: list[str]) -> list[Event]:
    """One text turn shaped exactly as ``Agent._process_chat_turn`` emits it.

    The deltas arrive inside the model-stream phase, so the ``text_output``
    phase that closes the turn nests under THAT phase, not under the
    executable's own call. ``Executable.run`` therefore cannot recognise its own
    turn boundary by parentage — only by the owning call id the marker carries.
    """
    stream_phase = TracePhase.start(context, "stream_model_response", "Stream model response")
    started_at = datetime.now(timezone.utc)
    start_seq = context.next_seq()
    events: list[Event] = [stream_phase.start_event()]
    events.extend(Event.delta(call_id=context.call_id, content=chunk, seq=context.next_seq()) for chunk in chunks)
    events.append(stream_phase.end_event(context))
    events.extend(
        completed_phase_events(
            context,
            name="text_output",
            label="Text output",
            started_at=started_at,
            ended_at=datetime.now(timezone.utc),
            start_seq=start_seq,
            result={"characters": sum(len(chunk) for chunk in chunks)},
            end_additional_data={RESULT_SEGMENT_BOUNDARY_KEY: context.call_id},
            parent_call_id=stream_phase.call_id,
        )
    )
    return events


class _MultiTurnTextSubAgent(Executable):
    """Non-reasoning sub-agent that streams answer text across two turns.

    Reproduces the real turn loop's emission shape: per-turn text deltas closed
    by a ``text_output`` trace-phase END event carrying the production
    ``RESULT_SEGMENT_BOUNDARY_KEY`` marker (built via ``completed_phase_events``,
    the same helper ``Agent._process_chat_turn`` uses). No reasoning deltas are
    emitted, so it proves the boundary separates turns for the non-reasoning case
    the old event-type heuristic missed. Intervening nested progress/tool events
    must NOT split a turn's own text.
    """

    _role = ExecutionType.SUB_AGENT

    async def _do(self, _input: str, context: ExecutionContext, **_kwargs) -> AsyncIterator[Event]:
        # Turn 1: interim narration, interleaved with nested progress/tool noise
        # that must not fragment the segment.
        yield Event.delta(call_id=context.call_id, content="I am ", seq=context.next_seq())
        yield Event.end(
            call_id="nested_progress",
            result={"ignored": True},
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            seq=context.next_seq(),
        )
        yield Event.delta(
            call_id=context.call_id,
            content={"type": TOOL_PROGRESS_CONTENT_TYPE, "phase": "running", "status": "Still searching..."},
            metadata=EventMetadata(content_type=TOOL_PROGRESS_CONTENT_TYPE),
            seq=context.next_seq(),
        )
        for event in _text_turn_events(context, ["narrowing the query."]):
            yield event
        # A nested tool END between turns must not itself trigger the boundary.
        yield Event.end(
            call_id="nested_tool",
            result={"ok": True},
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
            seq=context.next_seq(),
        )
        yield Event.delta(call_id=context.call_id, content="Rejected success claim.", seq=context.next_seq())
        yield Event(
            type=EventType.REFINEMENT,
            call_id=context.call_id,
            metadata=EventMetadata(additional_data={RESULT_SEGMENT_DISCARD_KEY: context.call_id}),
            seq=context.next_seq(),
        )
        # Turn 2: the final answer, closed by its own text_output boundary.
        for event in _text_turn_events(context, ["I could not retrieve yesterday's meetings."]):
            yield event


class _DescendantBoundaryLeakSubAgent(Executable):
    """A descendant's boundary must not split THIS executable's own segment.

    While this executable has an OPEN text segment mid-turn, a nested descendant
    sub-agent finishes a text turn and emits its own ``text_output``
    ``RESULT_SEGMENT_BOUNDARY_KEY`` marker. That descendant boundary streams up
    through this executable's ``run`` loop with a different ``call_id`` and a
    ``RESULT_SEGMENT_BOUNDARY_KEY`` naming the DESCENDANT as owner. It must be
    ignored so this executable's first turn is not fragmented, while this
    executable's OWN boundary (marker == own ``call_id``) still splits its two
    turns.
    """

    _role = ExecutionType.SUB_AGENT

    def _emit_descendant_boundary(self, context: ExecutionContext) -> list[Event]:
        # A nested descendant sub-agent whose own text_output boundary carries the
        # same marker key but names the descendant as the owning executable.
        descendant = ExecutionContext(
            call_id="descendant_sub_agent_call",
            parent_call_id=context.call_id,
            root_call_id=context.root_call_id,
        )
        return [
            Event.delta(
                call_id=descendant.call_id,
                content="descendant text",
                parent_call_id=context.call_id,
                root_call_id=context.root_call_id,
                seq=descendant.next_seq(),
            ),
            *_text_turn_events(descendant, ["descendant answer"]),
        ]

    async def _do(self, _input: str, context: ExecutionContext, **_kwargs) -> AsyncIterator[Event]:
        # Turn 1, opened mid-sentence: the descendant boundary lands here and must
        # NOT close this executable's segment.
        stream_phase = TracePhase.start(context, "stream_model_response", "Stream model response")
        yield stream_phase.start_event()
        started_at = datetime.now(timezone.utc)
        start_seq = context.next_seq()
        yield Event.delta(call_id=context.call_id, content="The meeting ", seq=context.next_seq())
        for event in self._emit_descendant_boundary(context):
            yield event
        yield Event(
            type=EventType.REFINEMENT,
            call_id="descendant_sub_agent_call",
            parent_call_id=context.call_id,
            metadata=EventMetadata(additional_data={RESULT_SEGMENT_DISCARD_KEY: "descendant_sub_agent_call"}),
            seq=context.next_seq(),
        )
        yield Event.delta(call_id=context.call_id, content="is at noon.", seq=context.next_seq())
        yield stream_phase.end_event(context)
        for event in completed_phase_events(
            context,
            name="text_output",
            label="Text output",
            started_at=started_at,
            ended_at=datetime.now(timezone.utc),
            start_seq=start_seq,
            result={"characters": 23},
            end_additional_data={RESULT_SEGMENT_BOUNDARY_KEY: context.call_id},
            parent_call_id=stream_phase.call_id,
        ):
            yield event
        # Turn 2: this executable's own boundary must still separate the turns.
        for event in _text_turn_events(context, ["Anything else?"]):
            yield event


class _SingleTurnTextSubAgent(Executable):
    """One text turn: its trailing boundary must not leave a stray separator."""

    _role = ExecutionType.SUB_AGENT

    async def _do(self, _input: str, context: ExecutionContext, **_kwargs) -> AsyncIterator[Event]:
        for event in _text_turn_events(context, ["The answer ", "is 42."]):
            yield event


class _NonRetryableFailingTool(Executable):
    _role = ExecutionType.TOOL

    async def _do(self, _input: str, context: ExecutionContext, **_kwargs) -> AsyncIterator[Event]:
        raise ToolExecutionError(
            message="Approval request timed out for tool 'calculator'",
            tool_name="calculator",
            execution_id=context.call_id,
            is_retryable=False,
            error_type="APPROVAL_TIMEOUT",
        )
        yield  # pragma: no cover


class _OpenRouterPaymentFailingAgent(Executable):
    _role = ExecutionType.AGENT

    async def _do(self, _input: str, context: ExecutionContext, **_kwargs) -> AsyncIterator[Event]:
        raise APIError(
            status_code=402,
            message="OpenRouter account or API key has insufficient credits",
            llm_provider="openrouter",
            model="openrouter/moonshotai/kimi-k3",
        )
        yield  # pragma: no cover


class _ResponsesQuotaFailingAgent(Executable):
    _role = ExecutionType.AGENT

    async def _do(self, _input: str, _context: ExecutionContext, **_kwargs) -> AsyncIterator[Event]:
        raise LLMProtocolError(
            "Responses stream ended with provider failure event",
            provider_error_type="insufficient_quota",
            provider_error_code="credit_balance_exhausted",
            model="openai/gpt-5",
        )
        yield  # pragma: no cover


@pytest.mark.parametrize(
    ("agent_class", "call_id", "conversation_id", "provider", "model"),
    [
        pytest.param(
            _OpenRouterPaymentFailingAgent,
            "root_call_402",
            "conv_402",
            "openrouter",
            "openrouter/moonshotai/kimi-k3",
            id="openrouter-402",
        ),
        pytest.param(
            _ResponsesQuotaFailingAgent,
            "root_call_quota",
            "conv_quota",
            "openai",
            "openai/gpt-5",
            id="responses-credit-balance-exhausted",
        ),
    ],
)
@pytest.mark.asyncio
async def test_provider_payment_error_reaches_stream_and_reopened_timeline(
    monkeypatch,
    agent_class,
    call_id,
    conversation_id,
    provider,
    model,
):
    terminal_outbox = AsyncMock(return_value="terminal-write")
    monkeypatch.setattr("agentflow_core.outbox_service.enqueue_outbox", terminal_outbox)
    monkeypatch.setattr(
        "agentflow_core.execution.recording.ExecutionService.log_execution_metrics",
        AsyncMock(),
    )

    from agentflow_core.database.connection import tenant_context

    async with tenant_context("payment-failure-test"):
        events = [
            event
            async for event in agent_class(name="payment_failure").run(
                "hello",
                call_id=call_id,
                conversation_id=conversation_id,
            )
        ]

    expected_classification = {
        "error_source": "provider",
        "error_category": "provider_payment_required",
        "retryable": False,
        "provider": provider,
        "model": model,
        "request_id": call_id,
    }
    error_content = next(event.content for event in events if event.type == EventType.ERROR)
    assert expected_classification.items() <= error_content.items()

    terminal_outbox.assert_awaited_once()
    assert terminal_outbox.await_args.args[0] == "record_text_segment"
    persisted = terminal_outbox.await_args.args[1]
    assistant = TimelineBuilder(
        [
            ConversationPartData(
                id=f"agent_error_{call_id}",
                conversation_id=persisted["conversation_id"],
                part_type="agent_text",
                seq=persisted["seq"],
                content=persisted["content"],
                call_id=persisted["call_id"],
                root_call_id=persisted["root_call_id"],
                started_at=datetime.now(timezone.utc),
                extra_metadata=persisted["extra_metadata"],
            )
        ],
        metrics=[],
    ).build()[0]
    assert expected_classification.items() <= assistant["metadata"].items()


@pytest.mark.asyncio
async def test_executable_error_info_preserves_explicit_non_retryable_tool_error():
    events = [
        event
        async for event in _NonRetryableFailingTool(name="calculator").run(
            runtime=build_tool_runtime_context(call_id="tool_call_approval_timeout"),
            input="{}",
            call_id="tool_call_approval_timeout",
        )
    ]

    error_event = next(event for event in events if event.type == EventType.ERROR)

    # Classification lives once at the event's top level; ``error_info`` is the
    # structured home for tool identity/inputs and does not repeat it.
    assert error_event.content["retryable"] is False
    assert error_event.content["error_category"] == "tool_approval"
    error_info = error_event.content["error_info"]
    assert "retryable" not in error_info
    assert "error_category" not in error_info
    assert error_info["tool_name"] == "calculator"


@pytest.mark.asyncio
async def test_tool_error_envelope_emits_each_diagnostic_once_and_unwraps_message():
    from agentflow_core.tools.tool import Tool

    def raise_provider_error(location: str) -> dict:
        # ``str(e)`` of a ``ToolError`` carries a "ToolError(Tool: x): " prefix, so the surfaced message must be
        # the raw cause, once.
        raise ToolError(
            "Invalid OpenWeatherMap API key.",
            tool_name="get_current_weather",
            error_type="CONFIGURATION_ERROR",
            is_retryable=False,
            inputs={"location": location},
        )

    tool = Tool(
        name="get_current_weather",
        description="Provider error probe",
        func=raise_provider_error,
    )

    events = [
        event
        async for event in tool.run(
            runtime=build_tool_runtime_context(call_id="weather_call"),
            input={"location": "Chicago"},
            call_id="weather_call",
            stream=False,
        )
    ]

    content = next(event for event in events if event.type == EventType.ERROR).content

    # Message is the root cause, not a wrapper prefix, and it is not doubled.
    assert content["error_message"] == "Invalid OpenWeatherMap API key."

    # Every diagnostic field appears exactly once, at the top level.
    assert content["error_category"] == "tool_configuration"
    assert content["error_source"] == "tool"
    assert content["retryable"] is False
    assert content["request_id"] == "weather_call"

    # ``error_info`` is the structured home for inputs / tool identity and does
    # not repeat any of the top-level diagnostic fields.
    error_info = content["error_info"]
    assert error_info["inputs"] == {"location": "Chicago"}
    assert error_info["tool_name"] == "get_current_weather"
    for duplicated in ("error_message", "error_type", "retryable", "error_source", "error_category", "request_id"):
        assert duplicated not in error_info


@pytest.mark.asyncio
async def test_persist_trace_phases_is_consumed_by_execution_context_not_runtime_kwargs():
    captured: dict[str, object] = {}

    class _CaptureKwargsAgent(Executable):
        _role = ExecutionType.AGENT

        async def _do(self, _input: str, context: ExecutionContext, **kwargs) -> AsyncIterator[Event]:
            captured["context_flag"] = context.persist_trace_phases
            captured["kwargs"] = kwargs
            yield Event.delta(call_id=context.call_id, content="ok", seq=context.next_seq())

    events = [
        event
        async for event in _CaptureKwargsAgent(name="capture_runtime_kwargs").run(
            input="hello",
            call_id="call_capture_runtime_kwargs",
            persist_trace_phases=True,
        )
    ]

    assert any(event.type == EventType.END for event in events)
    assert captured["context_flag"] is True
    assert "persist_trace_phases" not in captured["kwargs"]


@pytest.mark.asyncio
async def test_persist_trace_phases_rejects_non_boolean():
    with pytest.raises(ValueError, match="persist_trace_phases must be a boolean"):
        [
            event
            async for event in _SimpleAgent(name="reject_trace_phase_flag").run(
                input="hello",
                call_id="call_reject_trace_phase_flag",
                persist_trace_phases=1,
            )
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("label", "expected_label"),
    [(None, "Contract Tool"), ("   ", "Contract Tool"), ("contract_tool", "Contract Tool"), ("API_v2", "API_v2")],
)
async def test_executable_events_include_stable_identity_metadata(label: str | None, expected_label: str):
    tool = _SimpleTool(name="contract_tool", label=label)

    events = [
        event
        async for event in tool.run(
            runtime=build_tool_runtime_context(call_id="tool_contract"),
            input="{}",
            stream=True,
            verbose=True,
            call_id="tool_contract",
        )
    ]

    end_event = next(event for event in events if event.type == EventType.END and event.call_id == "tool_contract")
    delta_event = next(event for event in events if event.type == EventType.DELTA)
    assert delta_event.metadata is not None
    assert delta_event.metadata.content_type == "reasoning"
    assert delta_event.metadata.additional_data["custom"] == "yes"
    assert delta_event.metadata.additional_data["role"] == "tool"
    assert delta_event.metadata.additional_data["call_type"] == "tool"
    assert delta_event.metadata.additional_data["executable_type"] == "tool"
    assert delta_event.metadata.additional_data["executable_name"] == "contract_tool"

    assert end_event.metadata is not None
    assert end_event.metadata.additional_data["role"] == "tool"
    assert end_event.metadata.additional_data["call_type"] == "tool"
    assert end_event.metadata.additional_data["executable_type"] == "tool"
    assert end_event.metadata.additional_data["executable_name"] == "contract_tool"

    serialized = event_to_base_dict(end_event)
    assert tool.get_display_metadata()["display_name"] == expected_label
    assert tool.to_dict()["display_name"] == expected_label
    for event in events:
        if event.call_id == "tool_contract":
            assert event_to_public_dict(event)["metadata"]["display_name"] == expected_label
    assert tool.name == "contract_tool"
    assert serialized["metadata"]["role"] == "tool"
    assert serialized["metadata"]["call_type"] == "tool"
    assert serialized["metadata"]["executable_type"] == "tool"


def test_public_event_metadata_includes_primary_llm_metrics():
    event = Event.end(
        call_id="root_call",
        result="done",
        metrics=ExecutionMetrics(
            duration=125,
            success=True,
            input_tokens=1200,
            output_tokens=345,
            total_tokens=1545,
            total_cost=0.037,
            custom_metrics={
                "debug_capture": True,
                "primary_provider": "openai",
                "primary_model": "openai/gpt-5.4-mini-2026-08-01",
                "primary_requested_model": "openai/gpt-5.4-mini",
                "primary_resolved_model": "openai/gpt-5.4-mini-2026-07-15",
                "primary_served_model": "openai/gpt-5.4-mini-2026-08-01",
                "primary_input_tokens": 1200,
                "primary_output_tokens": 345,
                "primary_total_tokens": 1545,
                "primary_cache_read_tokens": 100,
                "primary_cache_creation_tokens": 25,
                "primary_input_cost_usd": 0.01,
                "primary_output_cost_usd": 0.02,
                "primary_cached_cost_usd": 0.003,
                "primary_cache_write_cost_usd": 0.004,
                "primary_total_cost_usd": 0.037,
                "primary_context_window_size": 128000,
                "primary_context_usage_percentage": 1.207,
                "primary_context_usage_summary": {
                    "version": 1,
                    "context_window_tokens": 128000,
                    "detail_available": True,
                    "categories": [{"id": "tools", "label": "Tools", "tokens": 75, "item_count": 3}],
                },
                "primary_context_usage_detail": {"categories": [{"items": [{"content": "raw schema"}]}]},
            },
        ),
        metadata=EventMetadata(content_type="markdown"),
    )

    public_event = event_to_public_dict(event)
    metadata = public_event["metadata"]
    custom_metrics = public_event["content"]["custom_metrics"]

    assert metadata["primary_provider"] == "openai"
    assert metadata["primary_model"] == "openai/gpt-5.4-mini-2026-08-01"
    assert metadata["primary_requested_model"] == "openai/gpt-5.4-mini"
    assert metadata["primary_resolved_model"] == "openai/gpt-5.4-mini-2026-07-15"
    assert metadata["primary_served_model"] == "openai/gpt-5.4-mini-2026-08-01"
    assert metadata["primary_input_tokens"] == 1200
    assert metadata["primary_output_tokens"] == 345
    assert metadata["primary_total_tokens"] == 1545
    assert metadata["primary_cache_read_tokens"] == 100
    assert metadata["primary_cache_creation_tokens"] == 25
    assert metadata["primary_input_cost_usd"] == 0.01
    assert metadata["primary_output_cost_usd"] == 0.02
    assert metadata["primary_cached_cost_usd"] == 0.003
    assert metadata["primary_cache_write_cost_usd"] == 0.004
    assert metadata["primary_total_cost_usd"] == 0.037
    assert metadata["primary_context_window_size"] == 128000
    assert metadata["primary_context_usage_percentage"] == 1.207
    assert metadata["primary_context_usage"]["input_tokens"] == 1200
    assert metadata["primary_context_usage"]["usage_ratio"] == 1200 / 128000
    assert metadata["primary_context_usage"]["categories"] == [
        {"id": "tools", "label": "Tools", "tokens": 1200, "item_count": 3}
    ]
    assert metadata["debug_capture"] is True
    assert "primary_context_usage_summary" in custom_metrics
    assert "primary_context_usage_detail" not in custom_metrics
    assert "primary_context_usage_detail" not in metadata


def test_end_event_total_cost_stays_numeric_with_an_exact_companion():
    """The SPA reads total_cost as a number; exactness rides in total_cost_exact.

    ``useUnifiedStream`` copies ``props.total_cost`` straight into
    ``metadata.cost``, and every reader of that takes it through a
    ``typeof value === 'number'`` guard. Serializing the Decimal as a string
    makes the cost silently vanish from the UI instead of failing loudly, so the
    legacy field stays numeric and the exact decimal gets the ``*_exact``
    companion that ``agentflow_core/app/endpoints/decimal_response.py`` established.
    """
    content = Event.end(
        call_id="root_call",
        result="done",
        metrics=ExecutionMetrics(total_cost=Decimal("0.001820000000000000123456789")),
    ).content

    assert isinstance(content["total_cost"], float)
    assert content["total_cost"] == 0.001820000000000000123456789
    assert content["total_cost_exact"] == "0.001820000000000000123456789"


def test_public_event_metadata_omits_missing_primary_llm_metrics():
    event = Event.end(
        call_id="root_call",
        result="done",
        metrics=ExecutionMetrics(
            duration=125,
            success=True,
            custom_metrics={
                "primary_provider": "openai",
                "primary_model": "openai/gpt-5.4-mini",
            },
        ),
        metadata=EventMetadata(content_type="markdown"),
    )

    metadata = event_to_public_dict(event)["metadata"]

    assert metadata["primary_provider"] == "openai"
    assert metadata["primary_model"] == "openai/gpt-5.4-mini"
    assert "primary_total_tokens" not in metadata
    assert "primary_context_usage_percentage" not in metadata


def test_public_event_metadata_rejects_invalid_primary_llm_metrics(monkeypatch):
    warnings = []
    monkeypatch.setattr(
        event_json.logger,
        "warning",
        lambda message, **kwargs: warnings.append((message, kwargs)),
    )
    event = Event.end(
        call_id="root_call",
        result="done",
        metrics=ExecutionMetrics(
            duration=125,
            success=True,
            custom_metrics={
                "primary_provider": "openai",
                "primary_model": "openai/gpt-5.4-mini",
                "primary_total_tokens": True,
                "primary_total_cost_usd": "3E-10",
                "primary_context_usage_percentage": False,
            },
        ),
        metadata=EventMetadata(content_type="markdown"),
    )

    metadata = event_to_public_dict(event)["metadata"]

    assert metadata["primary_provider"] == "openai"
    assert metadata["primary_model"] == "openai/gpt-5.4-mini"
    assert "primary_total_tokens" not in metadata
    assert "primary_total_cost_usd" not in metadata
    assert "primary_context_usage_percentage" not in metadata
    assert any(
        message == "SSE public metadata rejected invalid primary custom metric"
        and kwargs["event"] == "sse.public_primary_custom_metric_invalid"
        and kwargs["data"]
        == {
            "metric_key": "primary_total_tokens",
            "metric_type": "bool",
        }
        for message, kwargs in warnings
    )
    assert any(
        message == "SSE public metadata rejected invalid primary custom metric"
        and kwargs["data"]
        == {
            "metric_key": "primary_total_cost_usd",
            "metric_type": "str",
        }
        for message, kwargs in warnings
    )


@pytest.mark.asyncio
async def test_nested_trace_phase_events_emit_without_verbose_lifecycle_noise():
    tool = _NestedTracePhaseTool(name="trace_phase_visibility_tool")

    events = [
        event
        async for event in tool.run(
            runtime=build_tool_runtime_context(call_id="trace_phase_visibility"),
            input="{}",
            stream=True,
            verbose=False,
            call_id="trace_phase_visibility",
        )
    ]

    assert "hidden_nested_lifecycle" not in {event.call_id for event in events}

    phase_events = [
        event
        for event in events
        if event.metadata
        and event.metadata.additional_data
        and event.metadata.additional_data.get("trace_phase") is True
        and event.metadata.additional_data.get("phase_name") == "inner_phase"
    ]
    assert [event.type for event in phase_events] == [EventType.START, EventType.END]
    assert all(event.parent_call_id == "trace_phase_visibility" for event in phase_events)


def test_trace_diagnostic_phase_events_nest_under_parent_phase():
    context = ExecutionContext(call_id="agent_trace", root_call_id="agent_trace")
    parent_phase = TracePhase.start(context, "stream_model_response", "Stream model response")
    started_at = datetime.now(timezone.utc)
    completed_at = started_at + timedelta(milliseconds=25)

    events = _trace_diagnostic_phase_events(
        context,
        parent_phase=parent_phase,
        response_metadata={
            "_trace_diagnostics": {
                "stream_model_response": {
                    "spans": [
                        {
                            "name": "first_chunk_wait",
                            "label": "First chunk wait",
                            "started_at": started_at.isoformat(),
                            "completed_at": completed_at.isoformat(),
                            "input": {"model": "openai/gpt-5.4"},
                            "result": {"chunk_received": True},
                            "success": True,
                            # Every span carries these; a span with no open
                            # parent belongs directly to the container phase.
                            "span_id": 1,
                            "parent_span_id": None,
                        }
                    ]
                }
            }
        },
        section_name="stream_model_response",
    )

    assert [event.type for event in events] == [EventType.START, EventType.END]
    assert all(event.parent_call_id == parent_phase.call_id for event in events)
    assert all(event.root_call_id == "agent_trace" for event in events)
    assert events[0].metadata.additional_data["phase_name"] == "first_chunk_wait"
    assert events[0].metadata.display_name == "First chunk wait"
    assert events[1].content["result"] == {"chunk_received": True}


@pytest.mark.asyncio
async def test_executable_setup_failure_closes_open_span_and_deregisters(monkeypatch):
    class _FakeSpanContext:
        def __enter__(self):
            span_events.append("enter")
            return object()

        def __exit__(self, *_exc_info):
            span_events.append("exit")
            return False

    async def _fake_register(call_id: str):
        registered_calls.append(call_id)
        return asyncio.Event()

    async def _fake_deregister(call_id: str):
        deregistered_calls.append(call_id)

    def _fake_start_span(*_args, **_kwargs):
        return _FakeSpanContext()

    def _raise_start_llmobs_span(*_args, **_kwargs):
        raise RuntimeError("llmobs boom")

    registered_calls: list[str] = []
    deregistered_calls: list[str] = []
    span_events: list[str] = []
    monkeypatch.setattr(executable_module, "register_call", _fake_register)
    monkeypatch.setattr(executable_module, "deregister_call", _fake_deregister)
    monkeypatch.setattr("agentflow_core.observability.tracing.start_span", _fake_start_span)
    monkeypatch.setattr("agentflow_core.observability.llmobs.start_llmobs_span", _raise_start_llmobs_span)

    tool = _SimpleTool(name="setup_cleanup_tool")
    events = tool.run(
        runtime=build_tool_runtime_context(call_id="setup_cleanup"),
        input="{}",
        stream=True,
        verbose=True,
        call_id="setup_cleanup",
    )

    start_event = await anext(events)
    assert start_event.type == EventType.START

    with pytest.raises(RuntimeError, match="llmobs boom"):
        await anext(events)

    assert registered_calls == ["setup_cleanup"]
    assert deregistered_calls == ["setup_cleanup"]
    assert span_events == ["enter", "exit"]


@pytest.mark.asyncio
async def test_nested_executable_setup_failure_closes_prepare_execution_phase(monkeypatch):
    record_trace_phase = AsyncMock()
    monkeypatch.setattr("agentflow_core.execution.trace_phases.ExecutionService.record_trace_phase", record_trace_phase)

    def _raise_start_span(*_args, **_kwargs):
        raise RuntimeError("tracing setup failed")

    monkeypatch.setattr("agentflow_core.observability.tracing.start_span", _raise_start_span)

    tool = _SimpleTool(name="nested_setup_cleanup_tool")
    event_stream = tool.run(
        runtime=build_tool_runtime_context(call_id="nested_setup_cleanup", conversation_id="conv_1"),
        input="{}",
        stream=True,
        verbose=True,
        call_id="nested_setup_cleanup",
        parent_call_id="parent_call",
        root_call_id="parent_call",
        conversation_id="conv_1",
        persist_trace_phases=True,
    )

    with pytest.raises(RuntimeError, match="tracing setup failed"):
        _ = [event async for event in event_stream]

    for _ in range(3):
        if record_trace_phase.await_count:
            break
        await asyncio.sleep(0)

    prepare_record = next(
        call for call in record_trace_phase.await_args_list if call.kwargs.get("phase_name") == "prepare_execution"
    )
    assert prepare_record.kwargs["output_data"]["success"] is False
    assert prepare_record.kwargs["error_info"]["error_type"] == "RuntimeError"
    assert prepare_record.kwargs["status"] == "failed"


@pytest.mark.asyncio
async def test_executable_llmobs_close_failure_does_not_block_end_event(monkeypatch):
    class _FakeSpanContext:
        def __enter__(self):
            return object()

        def __exit__(self, *_exc_info):
            return False

    class _CloseBoomHandle:
        span = object()

        def close(self):
            close_calls.append("close")
            raise RuntimeError("close boom")

    def _fake_start_span(*_args, **_kwargs):
        return _FakeSpanContext()

    def _fake_start_llmobs_span(*_args, **_kwargs):
        return _CloseBoomHandle()

    def _fake_annotate_llmobs_span(*_args, **_kwargs):
        annotate_calls.append("annotate")

    close_calls: list[str] = []
    annotate_calls: list[str] = []
    monkeypatch.setattr("agentflow_core.observability.tracing.start_span", _fake_start_span)
    monkeypatch.setattr("agentflow_core.observability.llmobs.start_llmobs_span", _fake_start_llmobs_span)
    monkeypatch.setattr("agentflow_core.observability.llmobs.annotate_llmobs_span", _fake_annotate_llmobs_span)

    tool = _SimpleTool(name="close_cleanup_tool")

    events = [
        event
        async for event in tool.run(
            runtime=build_tool_runtime_context(call_id="close_cleanup"),
            input="{}",
            stream=True,
            verbose=True,
            call_id="close_cleanup",
        )
    ]

    assert close_calls == ["close"]
    assert annotate_calls == ["annotate"]
    assert events[-1].type == EventType.END
    assert events[-1].content["result"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("executable", "terminal_event"), [(_SimpleTool, EventType.END), (_NonRetryableFailingTool, EventType.ERROR)]
)
async def test_apm_failure_closes_owned_span_once_and_preserves_terminal_event(monkeypatch, executable, terminal_event):
    from unittest.mock import MagicMock

    span_context = MagicMock()
    span_context.__enter__.return_value.set_metric.side_effect = RuntimeError("metric failed")
    span_context.__exit__.side_effect = RuntimeError("close failed")
    monkeypatch.setattr("agentflow_core.observability.tracing.start_span", lambda *_args, **_kwargs: span_context)
    events = [
        event
        async for event in executable(name="trace_failure").run(
            runtime=build_tool_runtime_context(call_id="apm_failure"), input="{}", call_id="apm_failure", stream=True
        )
    ]
    assert sum(event.type == terminal_event for event in events) == 1
    span_context.__exit__.assert_called_once_with(None, None, None)


@pytest.mark.asyncio
async def test_executable_run_emits_finalize_execution_trace_phase(monkeypatch):
    record_trace_phase = AsyncMock()
    monkeypatch.setattr("agentflow_core.execution.trace_phases.ExecutionService.record_trace_phase", record_trace_phase)

    agent = _SimpleAgent(name="finalize_phase_agent")

    events = [
        event
        async for event in agent.run(
            input="{}",
            stream=True,
            verbose=True,
            call_id="finalize_phase",
            conversation_id="conv_1",
            persist_trace_phases=True,
        )
    ]

    phase_starts = [
        event
        for event in events
        if event.type == EventType.START and isinstance(event.content, dict) and event.content.get("role") == "phase"
    ]
    terminal_end_index = max(index for index, event in enumerate(events) if event.call_id == "finalize_phase")

    phase_names = [event.content["name"] for event in phase_starts]
    assert phase_names == ["finalize_execution", "persist_trace_phase"]
    assert all(event.parent_call_id == "finalize_phase" for event in phase_starts)
    assert all(event.metadata.show_in_timeline is False for event in phase_starts)

    finalize_start_index = next(
        index
        for index, event in enumerate(events)
        if event.type == EventType.START
        and event.metadata
        and event.metadata.additional_data.get("phase_name") == "finalize_execution"
    )
    assert finalize_start_index < terminal_end_index
    assert [call.kwargs["phase_name"] for call in record_trace_phase.await_args_list] == [
        "finalize_execution",
        "persist_trace_phase",
    ]


@pytest.mark.asyncio
async def test_nested_sub_agent_persists_prepare_execution_trace_phase(monkeypatch):
    record_trace_phase = AsyncMock()
    monkeypatch.setattr("agentflow_core.execution.trace_phases.ExecutionService.record_trace_phase", record_trace_phase)

    sub_agent = _ControlledSubAgent(name="prepare_execution_agent")
    event_stream = sub_agent.run(
        input="{}",
        stream=True,
        verbose=True,
        call_id="prepare_execution_call",
        parent_call_id="parent_call",
        root_call_id="parent_call",
        conversation_id="conv_1",
        persist_trace_phases=True,
    )
    events = [await anext(event_stream), await anext(event_stream)]
    next_event = asyncio.create_task(anext(event_stream))
    await sub_agent.entered.wait()
    assert not next_event.done()
    sub_agent.release.set()
    events.append(await next_event)
    events.extend([event async for event in event_stream])
    phase_names = [
        call.kwargs["phase_name"] for call in record_trace_phase.await_args_list if call.kwargs.get("phase_name")
    ]
    assert set(phase_names) == {"prepare_execution", "finalize_execution", "persist_trace_phase"}
    assert len(phase_names) == 3
    lifecycle_start = next(event for event in events if event.call_id == "prepare_execution_call")
    prepare_record = next(
        call for call in record_trace_phase.await_args_list if call.kwargs.get("phase_name") == "prepare_execution"
    )
    assert prepare_record.kwargs["started_at"] == lifecycle_start.timestamp
    prepare_events = [
        event
        for event in events
        if event.metadata and event.metadata.additional_data.get("phase_name") == "prepare_execution"
    ]
    assert [event.type for event in prepare_events] == [EventType.START, EventType.END]
    assert prepare_events[-1].content["success"] is True
    assert events[-1].type == EventType.END


@pytest.mark.asyncio
async def test_nested_sub_agent_backdates_prepare_execution_to_dispatch_start(monkeypatch):
    record_trace_phase = AsyncMock()
    monkeypatch.setattr("agentflow_core.execution.trace_phases.ExecutionService.record_trace_phase", record_trace_phase)

    execution_started_at = datetime.now(timezone.utc) - timedelta(milliseconds=800)
    events = [
        event
        async for event in _SimpleSubAgent(name="backdated_prepare_execution_agent").run(
            input="{}",
            stream=True,
            verbose=False,
            call_id="backdated_prepare_execution_call",
            parent_call_id="parent_call",
            root_call_id="parent_call",
            conversation_id="conv_1",
            persist_trace_phases=True,
            execution_started_at=execution_started_at,
        )
    ]

    prepare_end = next(
        event
        for event in events
        if event.type == EventType.END
        and event.metadata
        and event.metadata.additional_data.get("phase_name") == "prepare_execution"
    )
    assert prepare_end.content["started_at"] == execution_started_at.isoformat()
    prepare_record = next(
        call for call in record_trace_phase.await_args_list if call.kwargs.get("phase_name") == "prepare_execution"
    )
    assert prepare_record.kwargs["started_at"] == execution_started_at


@pytest.mark.asyncio
async def test_nested_sub_agent_closes_prepare_execution_when_do_fails(monkeypatch):
    record_trace_phase = AsyncMock()
    monkeypatch.setattr("agentflow_core.execution.trace_phases.ExecutionService.record_trace_phase", record_trace_phase)

    events = [
        event
        async for event in _FailingSubAgent(name="failing_prepare_execution_agent").run(
            input="{}",
            stream=True,
            verbose=True,
            call_id="failing_prepare_execution_call",
            parent_call_id="parent_call",
            root_call_id="parent_call",
            conversation_id="conv_1",
            persist_trace_phases=True,
        )
    ]

    prepare_events = [
        event
        for event in events
        if event.metadata and event.metadata.additional_data.get("phase_name") == "prepare_execution"
    ]
    assert [event.type for event in prepare_events] == [EventType.START, EventType.END]
    assert prepare_events[-1].content["success"] is False
    assert events[-1].type == EventType.ERROR
    assert events[-1].content["error_message"] == "We couldn't complete your request. Please try again."
    assert events[-1].content["error_type"] == "RuntimeError"


@pytest.mark.asyncio
async def test_nested_sub_agent_closes_prepare_execution_when_cancelled(monkeypatch):
    record_trace_phase = AsyncMock()
    monkeypatch.setattr("agentflow_core.execution.trace_phases.ExecutionService.record_trace_phase", record_trace_phase)

    events = []
    with pytest.raises(asyncio.CancelledError):
        async for event in _CancelledSubAgent(name="cancelled_prepare_execution_agent").run(
            input="{}",
            stream=True,
            verbose=True,
            call_id="cancelled_prepare_execution_call",
            parent_call_id="parent_call",
            root_call_id="parent_call",
            conversation_id="conv_1",
            persist_trace_phases=True,
        ):
            events.append(event)

    prepare_events = [
        event
        for event in events
        if event.metadata and event.metadata.additional_data.get("phase_name") == "prepare_execution"
    ]
    assert [event.type for event in prepare_events] == [EventType.START, EventType.END]
    assert prepare_events[-1].content["success"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("events_to_consume", [1, 2])
async def test_nested_sub_agent_closes_prepare_execution_when_stream_closes(
    monkeypatch,
    events_to_consume: int,
):
    record_trace_phase = AsyncMock()
    monkeypatch.setattr("agentflow_core.execution.trace_phases.ExecutionService.record_trace_phase", record_trace_phase)

    event_stream = _SimpleSubAgent(name="closed_prepare_execution_agent").run(
        input="{}",
        stream=True,
        verbose=True,
        call_id=f"closed_prepare_execution_call_{events_to_consume}",
        parent_call_id="parent_call",
        root_call_id="parent_call",
        conversation_id="conv_1",
        persist_trace_phases=True,
    )
    for _ in range(events_to_consume):
        await anext(event_stream)
    await event_stream.aclose()

    for _ in range(3):
        if record_trace_phase.await_count:
            break
        await asyncio.sleep(0)

    prepare_record = next(
        call for call in record_trace_phase.await_args_list if call.kwargs.get("phase_name") == "prepare_execution"
    )
    assert prepare_record.kwargs["output_data"]["success"] is False
    assert prepare_record.kwargs["error_info"]["error_type"] == "GeneratorExit"
    assert prepare_record.kwargs["status"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("events_to_consume", "phase_name"),
    [(1, "prepare_tool_execution"), (3, "execute_tool")],
)
async def test_tool_closes_open_phase_when_stream_closes(monkeypatch, events_to_consume: int, phase_name: str):
    from agentflow_core.tools.tool import Tool

    record_trace_phase = AsyncMock()
    monkeypatch.setattr("agentflow_core.execution.trace_phases.ExecutionService.record_trace_phase", record_trace_phase)

    tool = Tool(name="closed_prepare_tool", description="Close probe", func=lambda: "ok")
    context = ExecutionContext(
        call_id="closed_prepare_tool",
        root_call_id="closed_prepare_tool",
        conversation_id="conv_1",
        persist_trace_phases=True,
    )
    event_stream = tool._do(
        "{}",
        context,
        runtime=build_tool_runtime_context(call_id="closed_prepare_tool", conversation_id="conv_1"),
    )
    events = [await anext(event_stream) for _ in range(events_to_consume)]
    assert events[-1].metadata.additional_data["phase_name"] == phase_name
    await event_stream.aclose()

    for _ in range(3):
        if record_trace_phase.await_count:
            break
        await asyncio.sleep(0)

    prepare_record = next(
        call for call in record_trace_phase.await_args_list if call.kwargs.get("phase_name") == phase_name
    )
    assert prepare_record.kwargs["output_data"]["success"] is False
    assert prepare_record.kwargs["error_info"]["error_type"] == "GeneratorExit"
    assert prepare_record.kwargs["status"] == "failed"


@pytest.mark.asyncio
async def test_nested_tool_run_persists_finalize_execution_trace_phase(monkeypatch):
    record_trace_phase = AsyncMock()
    monkeypatch.setattr("agentflow_core.execution.trace_phases.ExecutionService.record_trace_phase", record_trace_phase)

    tool = _SimpleTool(name="finalize_phase_tool")

    events = [
        event
        async for event in tool.run(
            runtime=build_tool_runtime_context(call_id="finalize_phase_tool", conversation_id="conv_1"),
            input="{}",
            stream=True,
            verbose=True,
            call_id="finalize_phase_tool",
            conversation_id="conv_1",
            persist_trace_phases=True,
        )
    ]

    phase_events = [
        event
        for event in events
        if event.metadata
        and event.metadata.additional_data
        and event.metadata.additional_data.get("trace_phase") is True
        and event.metadata.additional_data.get("phase_name") == "finalize_execution"
    ]
    assert len(phase_events) == 2
    assert "finalize_execution" in {
        call.kwargs["phase_name"] for call in record_trace_phase.await_args_list if call.kwargs.get("phase_name")
    }


@pytest.mark.asyncio
async def test_finalize_execution_trace_persistence_failure_does_not_block_terminal_end(monkeypatch):
    record_trace_phase = AsyncMock(side_effect=RuntimeError("trace db unavailable"))
    monkeypatch.setattr("agentflow_core.execution.trace_phases.ExecutionService.record_trace_phase", record_trace_phase)

    agent = _SimpleAgent(name="finalize_phase_agent")

    events = [
        event
        async for event in agent.run(
            input="{}",
            stream=True,
            verbose=True,
            call_id="finalize_phase_persist_failure",
            conversation_id="conv_1",
            persist_trace_phases=True,
        )
    ]

    assert record_trace_phase.await_count == 2
    assert events[-1].type == EventType.END
    assert events[-1].call_id == "finalize_phase_persist_failure"


@pytest.mark.asyncio
async def test_non_stream_collection_includes_public_ui_metadata():
    async def _events():
        yield Event.delta(
            call_id="call_1",
            root_call_id="call_1",
            content={"value": 1},
            metadata=EventMetadata(content_type="dict", icon_color="blue", animation_type="pulse"),
            seq=0,
        )

    events = await collect_events_to_json(_events())

    assert events[0]["metadata"]["content_type"] == "json"
    assert events[0]["metadata"]["icon_color"] == "blue"
    assert events[0]["metadata"]["animation_type"] == "pulse"


@pytest.mark.asyncio
async def test_non_stream_collection_hides_trace_phase_events_by_default():
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    phase = TracePhase.start(context, "open_provider_stream", "Prepare/open provider stream")

    async def _events():
        yield phase.start_event()
        yield Event.delta(call_id="call_1", root_call_id="call_1", content="visible", seq=context.next_seq())
        yield phase.end_event(context)

    events = await collect_events_to_json(_events())

    assert [event["content"] for event in events] == ["visible"]
    assert all((event.get("metadata") or {}).get("trace_phase") is not True for event in events)


@pytest.mark.asyncio
async def test_non_stream_collection_includes_trace_phase_events_when_requested():
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    phase = TracePhase.start(context, "open_provider_stream", "Prepare/open provider stream")

    async def _events():
        yield phase.start_event()
        yield Event.delta(call_id="call_1", root_call_id="call_1", content="visible", seq=context.next_seq())
        yield phase.end_event(context)

    events = await collect_events_to_json(_events(), include_trace_phases=True)

    trace_events = [event for event in events if (event.get("metadata") or {}).get("trace_phase") is True]
    assert len(trace_events) == 2
    assert [event["content"] for event in events if event.get("type") == "delta"] == ["visible"]


@pytest.mark.asyncio
async def test_non_stream_aggregation_excludes_reasoning_case_insensitively():
    class _MixedCaseReasoningTool(Executable):
        _role = ExecutionType.TOOL

        async def _do(self, _input: str, context: ExecutionContext, **_kwargs) -> AsyncIterator[Event]:
            yield Event.delta(
                call_id=context.call_id,
                content="private reasoning",
                metadata=EventMetadata(content_type="Reasoning"),
                seq=context.next_seq(),
            )
            yield Event.delta(call_id=context.call_id, content="visible answer", seq=context.next_seq())

    tool = _MixedCaseReasoningTool(name="mixed_case_reasoning_tool")

    events = [
        event
        async for event in tool.run(
            runtime=build_tool_runtime_context(call_id="mixed_case_reasoning"),
            input="{}",
            stream=False,
            verbose=True,
            call_id="mixed_case_reasoning",
        )
    ]

    end_event = next(
        event for event in events if event.type == EventType.END and event.call_id == "mixed_case_reasoning"
    )
    assert end_event.content["result"] == "visible answer"


@pytest.mark.asyncio
async def test_same_agent_leads_direct_chat_and_reports_child_events_only_when_delegated():
    agent = _SingleTurnTextSubAgent(name="reusable_agent")
    for parent, role in ((None, "agent"), ("parent", "sub_agent")):
        events = [
            event
            async for event in agent.run(
                input="Answer.", call_id="answer", parent_call_id=parent, root_call_id=parent or "answer", verbose=True
            )
            if event.call_id == "answer"
        ]
        assert events[0].type == EventType.START
        assert events[0].content["role"] == role
        assert events[-1].type == EventType.END
        for event in events:
            assert event.metadata.additional_data["role"] == role
            assert event.metadata.additional_data["executable_type"] == role


async def _run_sub_agent_result(sub_agent: Executable) -> str:
    events = [
        event
        async for event in sub_agent.run(
            input="Find yesterday's meeting notes.",
            call_id="sub_agent_call",
            parent_call_id="parent_call",
            root_call_id="parent_call",
        )
    ]
    end_event = next(
        event for event in reversed(events) if event.type == EventType.END and event.call_id == "sub_agent_call"
    )
    return end_event.content["result"]


@pytest.mark.asyncio
async def test_tool_called_sub_agent_result_separates_cross_turn_text_segments():
    # Non-reasoning multi-turn: the two turns' text must not fuse mid-sentence.
    result = await _run_sub_agent_result(_MultiTurnTextSubAgent(name="multi_turn_sub_agent"))

    assert result == "I am narrowing the query.\n\nI could not retrieve yesterday's meetings."
    assert re.search(r"[a-z]\.[A-Z]", result) is None


@pytest.mark.asyncio
async def test_descendant_boundary_does_not_split_this_executables_segment():
    # A descendant sub-agent's own text_output boundary streams up through this
    # executable's run loop. It must be ignored (its boundary marker names the
    # descendant, not this executable), so this executable's first turn stays
    # whole, while this executable's OWN boundary still separates its two turns.
    result = await _run_sub_agent_result(_DescendantBoundaryLeakSubAgent(name="descendant_boundary_sub_agent"))

    assert result == "The meeting is at noon.\n\nAnything else?"
    # The descendant boundary did not fragment turn 1 mid-sentence...
    assert "The meeting \n\nis at noon." not in result
    # ...and this executable's own boundaries still separate its turns.
    assert re.search(r"[a-z]\.[A-Z]", result) is None


@pytest.mark.asyncio
async def test_single_turn_sub_agent_result_has_no_stray_separator():
    # One text turn: its trailing boundary must not introduce a separator.
    result = await _run_sub_agent_result(_SingleTurnTextSubAgent(name="single_turn_sub_agent"))

    assert result == "The answer is 42."


def test_visible_text_delta_excludes_reasoning_channel():
    reasoning = Event.delta(
        call_id="call_1",
        root_call_id="call_1",
        content="I should think through this.",
        metadata=EventMetadata(content_type="reasoning"),
        seq=0,
    )
    visible = Event.delta(call_id="call_1", root_call_id="call_1", content="Final answer.", seq=1)

    assert visible_text_delta(reasoning) is None
    assert visible_text_delta(visible) == "Final answer."


def test_get_end_event_result_reads_executable_result_payload():
    event = Event.end(call_id="call_1", root_call_id="call_1", result="Final answer.", seq=2)

    has_result, result = get_end_event_result(event)

    assert has_result is True
    assert result == "Final answer."


@pytest.mark.asyncio
async def test_non_stream_collection_rejects_malformed_event_without_synthetic_error():
    async def _events():
        yield Event.delta(
            call_id="call_1",
            root_call_id="call_1",
            content="missing seq",
            seq=None,
        )

    with pytest.raises(ValueError, match="Event missing seq"):
        await collect_events_to_json(_events())
