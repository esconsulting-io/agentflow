"""Opening the model stream is a peer of preparation, not part of it.

``prepare_model_stream`` covers only the agent-side work that precedes the
provider call (credential/budget reads, tool conversion, observability setup).
The ``await`` that hands the request to the provider and returns a usable
stream is recorded in its own diagnostic section and replayed as
``open_provider_stream``, a top-level sibling phase. Nesting it under
preparation filed seconds of provider latency inside a row labelled
"Prepare", so users read their own setup as the slow part.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents._models import LLMCallOverrides
from framework.agents.agent import (
    _OPEN_PROVIDER_STREAM_DIAGNOSTIC,
    _PREPARE_MODEL_STREAM_DIAGNOSTIC,
    _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
    Agent,
)
from framework.llm import litellm_service
from framework.llm.litellm_service import LiteLLMService
from framework.models.executable import EventType, ExecutionContext
from framework.utils.kwargs_utils import build_call_id

pytestmark = pytest.mark.unit

PROVIDER_SECONDS = 0.15


def _make_context() -> ExecutionContext:
    return ExecutionContext(
        call_id=build_call_id("agent"),
        root_call_id="root",
        conversation_history=[
            {"role": "system", "content": "system"},
            {"role": "user", "content": "hi"},
        ],
    )


def _fake_create_response(*, open_error: Exception | None = None):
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
            await asyncio.sleep(PROVIDER_SECONDS)
            if open_error is not None:
                raise open_error

        async def _stream():
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="ok"))])

        return _stream()

    return _create_response


async def _drain_chat(agent: Agent, context: ExecutionContext) -> list:
    events = []
    async for event, _payload in agent.chat(
        messages=list(context.conversation_history or []),
        context=context,
        params=LLMCallOverrides(model="openai/gpt-5.4"),
        tools=[],
        system_messages=[],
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


@pytest.mark.asyncio
async def test_model_stream_open_is_a_peer_row_not_a_prepare_child(monkeypatch):
    """The waterfall shows prepare and the provider wait as sibling rows."""
    agent = Agent(name="TestAgent")
    monkeypatch.setattr(agent.llm_service, "create_response", _fake_create_response())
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


@pytest.mark.asyncio
async def test_prepare_duration_excludes_the_provider_wait(monkeypatch):
    """Preparation is billed for preparation only — the bug this split fixes."""
    agent = Agent(name="TestAgent")
    monkeypatch.setattr(agent.llm_service, "create_response", _fake_create_response())
    context = _make_context()

    events = await _drain_chat(agent, context)

    prepare_end = _phase_event(events, "prepare_model_stream", EventType.END)
    provider_start = _phase_event(events, "open_provider_stream", EventType.START)
    provider_end = _phase_event(events, "open_provider_stream", EventType.END)

    # Preparation ends exactly where the provider call begins.
    assert prepare_end.timestamp == provider_start.timestamp

    # The provider wait keeps its measured duration through the replay, and
    # preparation no longer absorbs it (it used to report >= this value).
    assert provider_end.content["duration"] == pytest.approx(PROVIDER_SECONDS, abs=0.1)
    assert prepare_end.content["duration"] < PROVIDER_SECONDS


@pytest.mark.asyncio
async def test_failed_provider_open_still_reports_the_wait(monkeypatch):
    """A provider that errors after 150ms shows those 150ms against the provider."""
    agent = Agent(name="TestAgent")
    monkeypatch.setattr(
        agent.llm_service,
        "create_response",
        _fake_create_response(open_error=RuntimeError("provider refused the stream")),
    )
    context = _make_context()

    events = []
    with pytest.raises(RuntimeError):
        async for event, _payload in agent.chat(
            messages=list(context.conversation_history or []),
            context=context,
            params=LLMCallOverrides(model="openai/gpt-5.4"),
            tools=[],
            system_messages=[],
        ):
            if event is not None:
                events.append(event)

    prepare_end = _phase_event(events, "prepare_model_stream", EventType.END)
    provider_end = _phase_event(events, "open_provider_stream", EventType.END)
    assert prepare_end.content["success"] is False
    assert provider_end.content["success"] is False
    assert provider_end.parent_call_id == context.call_id
    assert provider_end.content["duration"] == pytest.approx(PROVIDER_SECONDS, abs=0.1)


@pytest.mark.asyncio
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


@pytest.mark.asyncio
async def test_responses_api_path_records_open_provider_stream_in_its_own_section():
    service = LiteLLMService()

    async def _fake_stream():
        yield SimpleNamespace(type="response.completed", response=SimpleNamespace(id="resp_1", output=[]))

    with (
        patch("framework.llm.litellm_service._litellm_any") as mock_litellm,
        patch(
            "framework.llm.litellm_service._prepare_provider_budget_attempt",
            new=AsyncMock(return_value=None),
        ),
        patch("framework.llm.litellm_service._mark_provider_budget_attempt_started", new=AsyncMock()),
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


@pytest.mark.asyncio
async def test_chat_completions_path_records_open_provider_stream_in_its_own_section():
    service = LiteLLMService()

    async def _fake_stream():
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="hi", reasoning_content=None, tool_calls=None))],
            model="openai/gpt-5.4",
        )

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch(
            "framework.llm.litellm_service._prepare_provider_budget_attempt",
            new=AsyncMock(return_value=None),
        ),
        patch("framework.llm.litellm_service._mark_provider_budget_attempt_started", new=AsyncMock()),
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
