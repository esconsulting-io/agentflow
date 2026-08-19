"""Open-window diagnostics must stream live, not after the provider stream opens.

The agent opens the provider stream inside a single ``await create_response()``.
For debug / agent-lab streams (``persist_trace_phases``) the agent runs that open
as a task and drains diagnostic phases from a channel, so each phase's ``start``
event reaches the client while the phase is still running instead of after the
whole provider-connect window. The default path keeps the inline await (no
channel, no cost).
"""

import asyncio
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from framework.agents.agent import Agent
from framework.llm.litellm_service import (
    _OPEN_PROVIDER_STREAM_DIAGNOSTIC,
    _TRACE_DIAGNOSTIC_CHANNEL_KEY,
    InvalidPreviousResponseIdError,
    _diagnostic_span,
)
from framework.models.executable import Event, EventType, ExecutionContext
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = pytest.mark.unit


class _NoopResponseChain:
    def prepare_metadata(self) -> dict:
        return {}

    async def record(self, _metadata: dict) -> None:
        return None

    async def handle_stale_id_error(self, _error: InvalidPreviousResponseIdError) -> None:
        return None


def _content_chunk(text: str, finish_reason: object | None = None):
    return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=text), finish_reason=finish_reason)])


class _ProviderOpenLLMService:
    """Fake service that records an ``open_provider_stream`` span, optionally
    blocking inside it on a release event to model a slow provider connect."""

    def __init__(self, *, block: bool, fail: bool = False, nested: bool = False, stale_first: bool = False) -> None:
        self._block = block
        self._fail = fail
        self._nested = nested
        self._stale_first = stale_first
        self.release = asyncio.Event()
        self.calls = 0
        self.returned = False
        self.cancelled = False
        self.channel_present: bool | None = None

    async def create_response(self, **kwargs):
        self.calls += 1
        response_metadata = kwargs["response_metadata"]
        self.channel_present = response_metadata.get(_TRACE_DIAGNOSTIC_CHANNEL_KEY) is not None
        with ExitStack() as spans:
            spans.enter_context(
                _diagnostic_span(
                    response_metadata,
                    _OPEN_PROVIDER_STREAM_DIAGNOSTIC,
                    "open_provider_stream",
                    "Open provider stream",
                )
            )
            if self._nested:
                spans.enter_context(
                    _diagnostic_span(
                        response_metadata,
                        _OPEN_PROVIDER_STREAM_DIAGNOSTIC,
                        "provider_credentials",
                        "Provider credentials",
                    )
                )
            try:
                if self._block:
                    await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
            if self._stale_first and self.calls == 1:
                raise InvalidPreviousResponseIdError(
                    model="openai/gpt-5.4",
                    previous_response_id="resp_stale",
                    cause=RuntimeError("stale response"),
                )
            if self._fail:
                raise RuntimeError("provider stream open failed")
        self.returned = True

        async def _stream():
            yield _content_chunk("hello")
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(), finish_reason="stop")])

        return _stream()


def _make_agent(service: _ProviderOpenLLMService) -> Agent:
    return Agent(
        name="LiveDiagnosticsAgent",
        llm_service=service,
        llm_config={"model": "openai/gpt-5.4", "temperature": 0.0},
    )


def _is_provider_open_start(event: Event) -> bool:
    return (
        event.type == EventType.START
        and event.metadata is not None
        and event.metadata.additional_data.get("phase_name") == "open_provider_stream"
    )


def _is_content_delta(event: Event) -> bool:
    return event.type == EventType.DELTA and isinstance(event.content, str) and bool(event.content)


@pytest.mark.asyncio
async def test_provider_open_start_reaches_client_while_open_is_pending():
    service = _ProviderOpenLLMService(block=True)
    agent = _make_agent(service)
    call_id = RealTestDataFactory.create_unique_id("live-call")
    context = ExecutionContext(
        call_id=call_id,
        root_call_id=call_id,
        conversation_id=RealTestDataFactory.create_unique_id("live-conversation"),
        message_id=RealTestDataFactory.create_unique_id("live-message"),
        persist_trace_phases=True,
        conversation_history=[{"role": "user", "content": "What's the weather?"}],
    )

    events: list[Event] = []
    saw_start_while_pending = False
    async for event, _payload in agent.chat(
        messages=context.conversation_history,
        context=context,
        response_chain=_NoopResponseChain(),
        tools=[],
    ):
        if event is None:
            continue
        events.append(event)
        if _is_provider_open_start(event):
            # The span published its start on entry; create_response is still
            # awaiting the release, so the event was delivered live.
            assert service.returned is False
            saw_start_while_pending = True
            service.release.set()

    assert service.channel_present is True
    assert saw_start_while_pending, "open_provider_stream start was never delivered before the stream opened"

    # The start must precede the first content delta.
    start_index = next(i for i, e in enumerate(events) if _is_provider_open_start(e))
    provider_start = events[start_index]
    prepare_end_events = [
        event
        for event in events
        if event.type == EventType.END
        and event.metadata is not None
        and event.metadata.additional_data.get("phase_name") == "prepare_model_stream"
    ]
    assert len(prepare_end_events) == 1
    prepare_end = prepare_end_events[0]
    assert prepare_end.content["success"] is True
    assert events.index(prepare_end) < start_index
    assert prepare_end.timestamp == provider_start.timestamp
    provider_end_events = [
        event
        for event in events
        if event.type == EventType.END
        and event.metadata is not None
        and event.metadata.additional_data.get("phase_name") == "open_provider_stream"
    ]
    assert len(provider_end_events) == 1
    provider_end = provider_end_events[0]
    assert provider_end.call_id == provider_start.call_id
    assert provider_end.parent_call_id == provider_start.parent_call_id
    assert provider_end.content["success"] is True
    delta_index = next(i for i, e in enumerate(events) if _is_content_delta(e))
    assert start_index < delta_index

    # Seqs stay monotonic across the whole call.
    seqs = [e.seq for e in events if e.seq is not None]
    assert seqs == sorted(seqs)
    assert len(seqs) == len(set(seqs))


@pytest.mark.asyncio
async def test_live_nested_diagnostics_preserve_span_parenting():
    service = _ProviderOpenLLMService(block=True, nested=True)
    agent = _make_agent(service)
    call_id = RealTestDataFactory.create_unique_id("nested-call")
    context = ExecutionContext(
        call_id=call_id,
        root_call_id=call_id,
        conversation_id=RealTestDataFactory.create_unique_id("nested-conversation"),
        message_id=RealTestDataFactory.create_unique_id("nested-message"),
        persist_trace_phases=True,
        conversation_history=[{"role": "user", "content": "What's the weather?"}],
    )

    events: list[Event] = []
    async for event, _payload in agent.chat(
        messages=context.conversation_history,
        context=context,
        response_chain=_NoopResponseChain(),
        tools=[],
    ):
        if event is not None:
            events.append(event)
        if event is not None and _is_provider_open_start(event):
            service.release.set()

    starts = {
        event.metadata.additional_data["phase_name"]: event
        for event in events
        if event.type == EventType.START
        and event.metadata is not None
        and event.metadata.additional_data.get("phase_name") in {"open_provider_stream", "provider_credentials"}
    }
    ends = {
        event.call_id: event
        for event in events
        if event.type == EventType.END
        and event.metadata is not None
        and event.metadata.additional_data.get("phase_name") in {"open_provider_stream", "provider_credentials"}
    }
    outer = starts["open_provider_stream"]
    inner = starts["provider_credentials"]
    assert inner.parent_call_id == outer.call_id
    assert ends[outer.call_id].content["success"] is True
    assert ends[inner.call_id].content["success"] is True


@pytest.mark.asyncio
async def test_default_path_registers_no_channel_but_still_emits_open_phases():
    service = _ProviderOpenLLMService(block=False)
    agent = _make_agent(service)
    call_id = RealTestDataFactory.create_unique_id("default-call")
    context = ExecutionContext(
        call_id=call_id,
        root_call_id=call_id,
        conversation_id=RealTestDataFactory.create_unique_id("default-conversation"),
        message_id=RealTestDataFactory.create_unique_id("default-message"),
        conversation_history=[{"role": "user", "content": "What's the weather?"}],
    )

    events: list[Event] = []
    async for event, _payload in agent.chat(
        messages=context.conversation_history,
        context=context,
        response_chain=_NoopResponseChain(),
        tools=[],
    ):
        if event is not None:
            events.append(event)

    # No channel is registered on the default path.
    assert service.channel_present is False
    # The open-window phase is still emitted (post-hoc harvest, unchanged).
    assert any(_is_provider_open_start(e) for e in events)
    seqs = [e.seq for e in events if e.seq is not None]
    assert seqs == sorted(seqs)
    assert len(seqs) == len(set(seqs))


@pytest.mark.asyncio
async def test_failed_provider_open_flushes_live_diagnostics_once():
    service = _ProviderOpenLLMService(block=False, fail=True)
    agent = _make_agent(service)
    call_id = RealTestDataFactory.create_unique_id("failed-call")
    context = ExecutionContext(
        call_id=call_id,
        root_call_id=call_id,
        conversation_id=RealTestDataFactory.create_unique_id("failed-conversation"),
        message_id=RealTestDataFactory.create_unique_id("failed-message"),
        persist_trace_phases=True,
        conversation_history=[{"role": "user", "content": "What's the weather?"}],
    )

    events: list[Event] = []
    with pytest.raises(RuntimeError, match="provider stream open failed"):
        async for event, _payload in agent.chat(
            messages=context.conversation_history,
            context=context,
            response_chain=_NoopResponseChain(),
            tools=[],
        ):
            if event is not None:
                events.append(event)

    provider_events = [event for event in events if _is_provider_open_start(event)]
    provider_end_events = [
        event
        for event in events
        if event.type == EventType.END
        and event.metadata is not None
        and event.metadata.additional_data.get("phase_name") == "open_provider_stream"
    ]
    assert len(provider_events) == 1
    assert len(provider_end_events) == 1
    prepare_end_events = [
        event
        for event in events
        if event.type == EventType.END
        and event.metadata is not None
        and event.metadata.additional_data.get("phase_name") == "prepare_model_stream"
    ]
    assert len(prepare_end_events) == 1
    assert prepare_end_events[0].content["success"] is True
    assert service.channel_present is True
    seqs = [event.seq for event in events if event.seq is not None]
    assert seqs == sorted(seqs)
    assert len(seqs) == len(set(seqs))


@pytest.mark.asyncio
async def test_stale_response_retry_keeps_live_diagnostics_connected():
    service = _ProviderOpenLLMService(block=False, stale_first=True)
    agent = _make_agent(service)
    call_id = RealTestDataFactory.create_unique_id("retry-call")
    context = ExecutionContext(
        call_id=call_id,
        root_call_id=call_id,
        conversation_id=RealTestDataFactory.create_unique_id("retry-conversation"),
        message_id=RealTestDataFactory.create_unique_id("retry-message"),
        persist_trace_phases=True,
        conversation_history=[{"role": "user", "content": "What's the weather?"}],
    )

    events: list[Event] = []
    async for event, _payload in agent.chat(
        messages=context.conversation_history,
        context=context,
        response_chain=_NoopResponseChain(),
        tools=[],
    ):
        if event is not None:
            events.append(event)

    starts = [event for event in events if _is_provider_open_start(event)]
    ends = [
        event
        for event in events
        if event.type == EventType.END
        and event.metadata is not None
        and event.metadata.additional_data.get("phase_name") == "open_provider_stream"
    ]
    assert service.calls == 2
    assert service.channel_present is True
    assert len(starts) == len(ends) == 2
    assert len({event.call_id for event in starts}) == 2
    assert [event.content["success"] for event in ends] == [False, True]

    seqs = [event.seq for event in events if event.seq is not None]
    assert seqs == sorted(seqs)
    assert len(seqs) == len(set(seqs))


@pytest.mark.asyncio
async def test_closing_live_open_diagnostics_cancels_provider_and_waiter():
    service = _ProviderOpenLLMService(block=True)
    agent = _make_agent(service)
    call_id = RealTestDataFactory.create_unique_id("cancelled-call")
    context = ExecutionContext(
        call_id=call_id,
        root_call_id=call_id,
        conversation_id=RealTestDataFactory.create_unique_id("cancelled-conversation"),
        message_id=RealTestDataFactory.create_unique_id("cancelled-message"),
        persist_trace_phases=True,
        conversation_history=[{"role": "user", "content": "What's the weather?"}],
    )

    stream = agent.chat(
        messages=context.conversation_history,
        context=context,
        response_chain=_NoopResponseChain(),
        tools=[],
    )
    phase_events: list[Event] = []
    while True:
        event, _payload = await stream.__anext__()
        assert event is not None
        phase_events.append(event)
        phase_name = event.metadata.additional_data.get("phase_name") if event.metadata else None
        if phase_name == "open_provider_stream" and event.type == EventType.START:
            break
    assert [event.metadata.additional_data.get("phase_name") for event in phase_events[:2]] == [
        "prepare_model_request",
        "prepare_model_request",
    ]
    waiting_next = asyncio.create_task(stream.__anext__())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert any(
        "next_transition" in getattr(task.get_coro(), "__qualname__", "")
        for task in asyncio.all_tasks()
        if task is not asyncio.current_task()
    )
    waiting_next.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting_next
    await stream.aclose()
    await asyncio.sleep(0)

    assert service.cancelled is True
    assert not any(
        "next_transition" in getattr(task.get_coro(), "__qualname__", "")
        for task in asyncio.all_tasks()
        if task is not asyncio.current_task()
    )
