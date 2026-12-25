"""Opening the model stream is a peer of preparation, not part of it.

``prepare_model_stream`` covers only the agent-side work that precedes the
provider call (credential/budget reads, tool conversion, observability setup).
The ``await`` that hands the request to the provider and returns a usable
stream is recorded in its own diagnostic section and replayed as
``open_provider_stream``, a top-level sibling phase. Nesting it under
preparation filed seconds of provider latency inside a row labelled
"Prepare", so users read their own setup as the slow part.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from agentflow_core.agents.agent import Agent
from agentflow_core.agents.turn_diagnostics import (
    _OPEN_PROVIDER_STREAM_DIAGNOSTIC,
    _PREPARE_MODEL_STREAM_DIAGNOSTIC,
    _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
)
from agentflow_core.llm import litellm_service
from agentflow_core.llm.billing import usage_recording
from agentflow_core.llm.litellm_service import LiteLLMService
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
from agentflow_core.models.call_overrides import LLMCallOverrides
from agentflow_core.models.executable import EventType, ExecutionContext
from agentflow_core.utils.kwargs_utils import build_call_id
from tests.fixtures.agent_chat import model_turn_inputs
from tests.fixtures.llm_clock import FakeLLMClock, fake_llm_clock

pytestmark = pytest.mark.usefixtures("isolate_accounting_admission_for_provider_protocol")

PROVIDER_SECONDS = 0.15


@pytest.fixture
def stream_phase_clock():
    with fake_llm_clock() as clock:
        yield clock


def _make_context() -> ExecutionContext:
    return ExecutionContext(
        call_id=build_call_id("agent"),
        root_call_id="root",
        conversation_history=[
            {"role": "system", "content": "system"},
            {"role": "user", "content": "hi"},
        ],
    )


def _fake_create_response(clock: FakeLLMClock, *, open_error: Exception | None = None):
    """Stand in for the LLM service, recording the provider-open span."""

    async def _create_response(**kwargs):
        response_metadata = kwargs["response_metadata"]
        with litellm_service._diagnostic_span(
            response_metadata,
            _OPEN_PROVIDER_STREAM_DIAGNOSTIC,
            "open_provider_stream",
            "Open provider stream",
            input_data={"operation": "responses_api", "model": "openai/gpt-5.4"},
        ):
            clock.advance(PROVIDER_SECONDS)
            if open_error is not None:
                raise open_error

        async def _stream():
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="ok"))])

        return _stream()

    return _create_response


async def _drain_chat(agent: Agent, context: ExecutionContext) -> list:
    events = []
    async for event, _payload in agent.chat(
        **model_turn_inputs(
            agent,
            messages=list(context.conversation_history or []),
            context=context,
            params=LLMCallOverrides(model="openai/gpt-5.4"),
            tools=[],
            system_messages=[],
        )
    ):
        if event is not None:
            events.append(event)
    return events


def _phase_event(events: list, phase_name: str, event_type: EventType):
    matches = [
        event
        for event in events
        if event.type is event_type
        and event.metadata is not None
        and event.metadata.additional_data.get("phase_name") == phase_name
    ]
    assert len(matches) == 1, f"expected one {phase_name} {event_type} event, got {len(matches)}"
    return matches[0]


async def test_model_stream_open_is_a_peer_row_not_a_prepare_child(monkeypatch, stream_phase_clock):
    """The waterfall shows prepare and the provider wait as sibling rows."""
    agent = Agent(name="TestAgent")
    monkeypatch.setattr(agent.llm_service, "create_response", _fake_create_response(stream_phase_clock))
    context = _make_context()

    events = await _drain_chat(agent, context)

    prepare_start = _phase_event(events, "prepare_model_stream", EventType.START)
    provider_start = _phase_event(events, "open_provider_stream", EventType.START)

    # Both hang off the agent call itself — peers, not parent/child.
    assert prepare_start.parent_call_id == context.call_id
    assert provider_start.parent_call_id == context.call_id

    # Synchronous client setup is intentionally not a trace phase.
    prepare_children = [event for event in events if event.parent_call_id == prepare_start.call_id]
    child_names = {event.metadata.additional_data.get("phase_name") for event in prepare_children}
    assert child_names == set()

    # The payload the SPA reads is carried through the replay unchanged.
    assert provider_start.content["input"] == {"operation": "responses_api", "model": "openai/gpt-5.4"}
    assert provider_start.metadata.display_name == "Open provider stream"


async def test_prepare_duration_excludes_the_provider_wait(monkeypatch, stream_phase_clock):
    """Preparation is billed for preparation only — the bug this split fixes."""
    agent = Agent(name="TestAgent")
    monkeypatch.setattr(agent.llm_service, "create_response", _fake_create_response(stream_phase_clock))
    context = _make_context()

    events = await _drain_chat(agent, context)

    prepare_end = _phase_event(events, "prepare_model_stream", EventType.END)
    provider_start = _phase_event(events, "open_provider_stream", EventType.START)
    provider_end = _phase_event(events, "open_provider_stream", EventType.END)

    # Preparation ends exactly where the provider call begins.
    assert prepare_end.timestamp == provider_start.timestamp

    # The provider wait keeps its measured duration through the replay, and
    # preparation no longer absorbs it (it used to report >= this value).
    assert provider_end.content["duration"] == PROVIDER_SECONDS
    assert prepare_end.content["duration"] == 0.0


async def test_failed_provider_open_still_reports_the_wait(monkeypatch, stream_phase_clock):
    """A provider that errors after 150ms shows those 150ms against the provider."""
    agent = Agent(name="TestAgent")
    monkeypatch.setattr(
        agent.llm_service,
        "create_response",
        _fake_create_response(stream_phase_clock, open_error=RuntimeError("provider refused the stream")),
    )
    context = _make_context()

    events = []
    with pytest.raises(RuntimeError):
        async for event, _payload in agent.chat(
            **model_turn_inputs(
                agent,
                messages=list(context.conversation_history or []),
                context=context,
                params=LLMCallOverrides(model="openai/gpt-5.4"),
                tools=[],
                system_messages=[],
            )
        ):
            if event is not None:
                events.append(event)

    prepare_end = _phase_event(events, "prepare_model_stream", EventType.END)
    provider_end = _phase_event(events, "open_provider_stream", EventType.END)
    assert prepare_end.content["success"] is False
    assert provider_end.content["success"] is False
    assert provider_end.parent_call_id == context.call_id
    assert provider_end.content["duration"] == PROVIDER_SECONDS


async def test_closing_after_model_stream_start_persists_failed_phase(monkeypatch, stream_phase_clock):
    """Closing the chat generator cannot leave the visible stream phase open."""
    agent = Agent(name="TestAgent")
    monkeypatch.setattr(agent.llm_service, "create_response", _fake_create_response(stream_phase_clock))
    context = _make_context()
    context.conversation_id = "conv_1"
    context.persist_trace_phases = True
    persisted_events = []
    monkeypatch.setattr(
        "agentflow_core.agents.model_stream.queue_trace_phase_persistence",
        lambda _context, event: persisted_events.append(event),
    )

    stream = agent.chat(
        **model_turn_inputs(
            agent,
            messages=list(context.conversation_history or []),
            context=context,
            params=LLMCallOverrides(model="openai/gpt-5.4"),
            tools=[],
            system_messages=[],
        )
    )
    while True:
        event, _payload = await stream.__anext__()
        if (
            event is not None
            and event.type is EventType.START
            and event.metadata
            and event.metadata.additional_data.get("phase_name") == _STREAM_MODEL_RESPONSE_DIAGNOSTIC
        ):
            break

    await stream.aclose()

    phase_ends = [
        event
        for event in persisted_events
        if event.type is EventType.END
        and event.metadata
        and event.metadata.additional_data.get("phase_name") == _STREAM_MODEL_RESPONSE_DIAGNOSTIC
    ]
    assert len(phase_ends) == 1
    assert phase_ends[0].content["success"] is False
    assert phase_ends[0].content["error_type"] == "GeneratorExit"


async def test_metadata_only_first_chunk_does_not_start_ttft_clock(monkeypatch):
    agent = Agent(name="TestAgent")

    async def _create_response(**kwargs):
        response_metadata = kwargs["response_metadata"]
        with litellm_service._diagnostic_span(
            response_metadata,
            _OPEN_PROVIDER_STREAM_DIAGNOSTIC,
            "open_provider_stream",
            "Open provider stream",
            input_data={"operation": "responses_api", "model": "openai/gpt-5.4"},
        ):
            pass

        async def _stream():
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(), finish_reason="stop")])

        return _stream()

    monkeypatch.setattr(agent.llm_service, "create_response", _create_response)
    context = _make_context()

    await _drain_chat(agent, context)

    assert "first_llm_first_chunk_seconds" not in context.custom_metrics


# ---------------------------------------------------------------------------
# Producer side: both provider call paths record the span in its own section.
# ---------------------------------------------------------------------------


def _section_spans(response_metadata: dict, section: str) -> list[dict]:
    return response_metadata["_trace_diagnostics"].get(section, {}).get("spans", [])


def _assert_provider_span_is_isolated(response_metadata: dict, *, operation: str) -> None:
    [provider_span] = _section_spans(response_metadata, _OPEN_PROVIDER_STREAM_DIAGNOSTIC)
    assert provider_span["name"] == "open_provider_stream"
    # The SPA keys rows off the name and renders the label; both are contracts.
    assert provider_span["label"] == "Open provider stream"
    assert provider_span["input"] == {"operation": operation, "model": "openai/gpt-5.4"}
    prepare_names = [span["name"] for span in _section_spans(response_metadata, _PREPARE_MODEL_STREAM_DIAGNOSTIC)]
    assert "open_provider_stream" not in prepare_names


def _assert_stream_processing_is_a_stream_sibling(response_metadata: dict) -> None:
    spans = _section_spans(response_metadata, _STREAM_MODEL_RESPONSE_DIAGNOSTIC)
    processing_span = next(span for span in spans if span["name"] == "stream_processing")
    assert processing_span["parent_span_id"] is None
    assert processing_span["success"] is True


def _assert_provider_request_setup(
    response_metadata: dict, *, chat_completions: bool = False, effective_model: str = "openai/gpt-5.4"
) -> None:
    [setup_span] = [
        span
        for span in _section_spans(response_metadata, _PREPARE_MODEL_STREAM_DIAGNOSTIC)
        if span["name"] == "provider_request_setup"
    ]
    assert setup_span["label"] == "Prepare provider request"
    assert setup_span["result"] == {"effective_model": effective_model, "chat_completions": chat_completions}
    assert setup_span["success"] is True


@pytest.fixture
def trace_provider_credentials(monkeypatch, fake_tenant_llm):
    fake_tenant_llm.credentials = ResolvedLiteLLMCredentials(
        billing_scope_id="trace-provider", credential_version_id="trace-version"
    )
    monkeypatch.setattr(
        "agentflow_core.llm.billing.dispatch_admission.arm_provider_dispatch_accounting", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(usage_recording, "record_llm_usage_event", AsyncMock())


async def test_responses_api_path_records_open_provider_stream_in_its_own_section(
    admitted_budget_context, trace_provider_credentials, stream_pricing_stub
):
    service = LiteLLMService()

    async def _fake_stream():
        yield SimpleNamespace(type="response.completed", response=SimpleNamespace(id="resp_1", output=[]))

    with (
        patch("agentflow_core.llm.providers.litellm_transport.litellm") as mock_litellm,
    ):
        mock_litellm.aresponses = AsyncMock(return_value=_fake_stream())
        mock_litellm.num_retries = 3
        mock_litellm.request_timeout = 60
        mock_litellm.max_budget = 100
        mock_litellm.budget_duration = "30d"

        response_metadata: dict = {}
        stream = await service.create_response(
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=True,
            response_metadata=response_metadata,
        )
        async for _ in stream:
            pass

    _assert_provider_span_is_isolated(response_metadata, operation="responses_api")
    _assert_provider_request_setup(response_metadata)


async def test_chat_fallback_closes_provider_request_setup_with_chat_route():
    service = LiteLLMService()
    response_metadata: dict = {}
    expected_stream = object()
    create_chat_completion = AsyncMock(return_value=expected_stream)

    with patch.object(service, "create_chat_completion", create_chat_completion):
        stream = await service.create_response(
            messages=[{"role": "user", "content": "hi"}],
            model="anthropic/claude-sonnet-4-6",
            temperature=0.7,
            stream=True,
            response_metadata=response_metadata,
            _resolved_model=SimpleNamespace(model="anthropic/claude-sonnet-4-6"),
        )

    assert stream is expected_stream
    _assert_provider_request_setup(
        response_metadata, chat_completions=True, effective_model="anthropic/claude-sonnet-4-6"
    )
    create_chat_completion.assert_awaited_once()


async def test_chat_transport_ignores_a_stored_previous_response_id_and_sends_full_history():
    service = LiteLLMService()
    create_chat_completion = AsyncMock(return_value=object())
    history = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": "second"},
    ]

    with patch.object(service, "create_chat_completion", create_chat_completion):
        await service.create_response(
            messages=history,
            model="anthropic/claude-sonnet-4-6",
            temperature=0.7,
            stream=True,
            response_metadata={"previous_response_id": "resp_stale"},
            _resolved_model=SimpleNamespace(model="anthropic/claude-sonnet-4-6"),
        )

    create_chat_completion.assert_awaited_once()
    assert create_chat_completion.await_args.kwargs["messages"] == history


async def test_chat_completions_path_records_open_provider_stream_in_its_own_section(
    admitted_budget_context, trace_provider_credentials, stream_pricing_stub
):
    service = LiteLLMService()

    async def _fake_stream():
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="hi", reasoning_content=None, tool_calls=None))],
            model="openai/gpt-5.4",
        )

    with (
        patch("agentflow_core.llm.providers.litellm_transport.litellm") as mock_litellm,
    ):
        import litellm as _real_litellm

        mock_litellm.exceptions = _real_litellm.exceptions
        mock_litellm.acompletion = AsyncMock(return_value=_fake_stream())

        response_metadata: dict = {}
        stream = await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=True,
            response_metadata=response_metadata,
        )
        async for _ in stream:
            pass

    _assert_provider_span_is_isolated(response_metadata, operation="chat_completion")
    _assert_stream_processing_is_a_stream_sibling(response_metadata)
    spans = _section_spans(response_metadata, _STREAM_MODEL_RESPONSE_DIAGNOSTIC)
    processing_span = next(span for span in spans if span["name"] == "stream_processing")
    provider_span = next(span for span in spans if span["name"] == "provider_stream_duration")
    assert processing_span["parent_span_id"] is None
    assert provider_span["parent_span_id"] is None
