"""
Tests for LiteLLMService core create_chat_completion logic.

Covers model validation, message normalization, response_format guardrails,
temperature normalization, budget enforcement, and token counting fallback.
Only litellm.acompletion is mocked; internal methods are exercised for real.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone
from enum import Enum
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from framework.llm.litellm_service import (
    _BudgetReservationBundle,
    _preflight_litellm_params,
    _preserve_reasoning_content_for_dispatch,
    _strip_internal_message_keys,
)
from framework.models.enums import CACHED_TOOL_RESULT_KEY, USER_TURN_STARTED_AT_KEY
from framework.models.executable import ExecutionContext

pytestmark = [
    pytest.mark.core,
    pytest.mark.unit,
]


def test_deepseek_v4_tool_turn_preserves_reasoning_content_for_replay():
    """DeepSeek V4 rejects a tool continuation that drops its prior CoT."""
    message = {
        "role": "assistant",
        "content": "I will look that up.",
        "reasoning_content": "Need to call the lookup tool.",
        "tool_calls": [{"id": "call_1"}],
    }

    assert _preserve_reasoning_content_for_dispatch(message, "openrouter/deepseek/deepseek-v4-pro") is True
    _strip_internal_message_keys(
        message,
        keep_reasoning_content=_preserve_reasoning_content_for_dispatch(
            message,
            "openrouter/deepseek/deepseek-v4-pro",
        ),
    )
    assert message["reasoning_content"] == "Need to call the lookup tool."

    non_tool_message = {
        "role": "assistant",
        "content": "answer",
        "reasoning_content": "private transcript",
    }
    assert _preserve_reasoning_content_for_dispatch(non_tool_message, "openrouter/deepseek/deepseek-v4-pro") is False
    _strip_internal_message_keys(non_tool_message)
    assert "reasoning_content" not in non_tool_message


def test_user_turn_send_time_sidecar_never_reaches_the_provider():
    """The raw send time is AgentFlow bookkeeping, not a provider field.

    The rendered ``<sent_at/>`` anchor is already inside ``content``; the
    timestamp itself exists only so the live turn can be rendered
    byte-identically to the replay of the same part.
    """
    message = {
        "role": "user",
        "content": '<turn_context>\n<sent_at utc="2026-04-20T14:30:05+00:00"/>\n</turn_context>\n\nhello',
        USER_TURN_STARTED_AT_KEY: datetime(2026, 4, 20, 14, 30, 5, tzinfo=timezone.utc),
    }

    _strip_internal_message_keys(message)

    assert message == {
        "role": "user",
        "content": '<turn_context>\n<sent_at utc="2026-04-20T14:30:05+00:00"/>\n</turn_context>\n\nhello',
    }


@contextlib.contextmanager
def _authenticated_user(user_id: str, tenant_name: str):
    from framework.context.tool_context import current_auth_principal
    from tests.fixtures.principals import authenticated_principal_fixture

    token = current_auth_principal.set(authenticated_principal_fixture(user_id=user_id, tenant_name=tenant_name))
    try:
        yield
    finally:
        current_auth_principal.reset(token)


# ---------------------------------------------------------------------------
# Fixture: build a LiteLLMService with litellm side-effects suppressed
# ---------------------------------------------------------------------------


@pytest.fixture()
def service():
    """Create a LiteLLMService with litellm global config writes suppressed."""
    with patch("framework.llm.litellm_service.litellm"):
        from framework.llm.litellm_service import LiteLLMService

        svc = LiteLLMService.__new__(LiteLLMService)
        svc.default_model = "openai/gpt-5.4"
        svc.request_timeout = 60
        svc.enable_token_counting = True
        svc.enable_cost_tracking = True
        svc.enable_overhead_monitoring = False
        svc._tenant_llm_service = None
        svc._llm_semaphore = asyncio.BoundedSemaphore(1)
        return svc


def test_llmobs_setup_skips_payload_build_when_llmobs_inactive():
    """Disabled LLMObs must not walk/materialize the full message history."""
    from framework.llm import litellm_service

    with (
        patch("framework.llm.litellm_service.llmobs_active", return_value=False),
        patch("framework.llm.litellm_service.build_prompt_metadata", side_effect=AssertionError("prompt built")),
        patch("framework.llm.litellm_service.build_input_data", side_effect=AssertionError("input built")),
    ):
        model_provider, prompt, input_data, tags = litellm_service._llmobs_setup(
            target_model="openai/gpt-5.4",
            normalized_messages=[{"role": "user", "content": "x" * 1000}],
            stream=True,
            tool_choice=None,
            tools=None,
            reasoning_effort="low",
            reasoning_summary=None,
            tag_operation="responses_api",
        )

    assert model_provider == "openai"
    assert prompt == {}
    assert input_data == []
    assert tags == {
        "llm.model": "openai/gpt-5.4",
        "llm.stream": "True",
        "llm.operation": "responses_api",
    }


@pytest.mark.asyncio
async def test_create_chat_completion_handles_disabled_llmobs_payloads(service):
    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
        usage=SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=5,
            prompt_tokens_details=SimpleNamespace(cached_tokens=4),
        ),
    )
    annotation_prompts = []

    @contextlib.contextmanager
    def fake_annotation_context(*, prompt=None, tags=None):  # noqa: ARG001
        annotation_prompts.append(prompt)
        yield None

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service._llmobs_payloads_enabled", return_value=False),
        patch("framework.llm.litellm_service.build_prompt_metadata", side_effect=AssertionError("prompt built")),
        patch("framework.llm.litellm_service.build_input_data", side_effect=AssertionError("input built")),
        patch("framework.llm.litellm_service.annotation_context", side_effect=fake_annotation_context),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()) as mock_start_llm_span,
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4")),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=SimpleNamespace(params={})),
        ),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
    ):
        mock_litellm.get_supported_openai_params.return_value = ["temperature", "stream", "reasoning_effort"]
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)

        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=1.0,
            stream=False,
        )

    assert annotation_prompts == [{}]
    assert mock_start_llm_span.call_args.kwargs["input_data"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provenance", "expect_blocks", "expected_suppressed"),
    [
        ({"model": "anthropic/claude-sonnet-4-20250514"}, True, 0),
        ({"model": "anthropic/claude-3-7-sonnet-20250219"}, False, 1),
        # Rows written before the dict was trimmed still carry provider/transport.
        (
            {
                "provider": "anthropic",
                "model": "anthropic/claude-sonnet-4-20250514",
                "transport": "chat",
            },
            True,
            0,
        ),
        ({"status": "legacy_missing"}, False, 1),
        # No marker at all: every message carrying signed blocks states its
        # provenance, live or rebuilt, so an absent marker is untrusted.
        (None, False, 1),
    ],
)
async def test_chat_boundary_fences_persisted_anthropic_thinking_blocks(
    service, provenance, expect_blocks, expected_suppressed
):
    """Only exact persisted provenance may cross the Anthropic dispatch boundary."""
    from framework.services.tenant_llm_service import ResolvedTenantModel, TenantModelPolicy

    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_1")
    thinking_blocks = [{"type": "thinking", "thinking": "private", "signature": "sig"}]
    assistant_message = {
        "role": "assistant",
        "content": "",
        "thinking_blocks": thinking_blocks,
    }
    if provenance is not None:
        assistant_message["reasoning_provenance"] = provenance
    response_metadata = {}

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service._llmobs_payloads_enabled", return_value=False),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch(
            "framework.llm.litellm_service.annotation_context",
            side_effect=lambda **_kwargs: contextlib.nullcontext(),
        ),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=SimpleNamespace(params={})),
        ),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
    ):
        mock_litellm.get_supported_openai_params.return_value = ["temperature", "stream", "max_tokens"]
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await service.create_chat_completion(
            messages=[assistant_message],
            model="anthropic/claude-sonnet-4-20250514",
            temperature=0.7,
            stream=False,
            context=context,
            _resolved_model=ResolvedTenantModel(
                model="anthropic/claude-sonnet-4-20250514",
                policy=TenantModelPolicy("platform", frozenset(), frozenset()),
            ),
            _model_pricing_checked=True,
            response_metadata=response_metadata,
        )

    dispatched = mock_litellm.acompletion.call_args.kwargs["messages"][0]
    assert ("thinking_blocks" in dispatched) is expect_blocks
    assert "reasoning_provenance" not in dispatched
    assert response_metadata.get("reasoning_blocks_replay_suppressed", 0) == expected_suppressed


async def _assert_semaphore_permits(semaphore: asyncio.Semaphore, expected: int) -> None:
    """Assert public acquire/release behavior without inspecting private state."""
    acquired = 0
    try:
        for _ in range(expected):
            await asyncio.wait_for(semaphore.acquire(), timeout=0.05)
            acquired += 1
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(semaphore.acquire(), timeout=0.01)
    finally:
        for _ in range(acquired):
            semaphore.release()


# ---------------------------------------------------------------------------
# 1. create_chat_completion requires model
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_chat_completion_requires_model(service):
    service.default_model = ""
    with pytest.raises(ValueError, match="Model must be specified"):
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="",
            temperature=0.7,
        )


@pytest.mark.asyncio
async def test_create_chat_completion_forwards_per_call_request_timeout(service):
    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=False,
            request_timeout=240,
        )

    assert mock_litellm.acompletion.call_args.kwargs["timeout"] == 240


@pytest.mark.asyncio
async def test_non_stream_chat_completion_protocol_leak_fails_at_llm_boundary(service):
    from framework.llm.litellm_service import LLMProtocolError

    fake_response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content='analysis to=slack_get_message {"channel":"C1"}',
                    tool_calls=None,
                )
            )
        ],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )
    tools = [
        {
            "type": "function",
            "function": {
                "name": "slack_get_message",
                "description": "Fetch a Slack message.",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=SimpleNamespace(params={})),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4")),
        ),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch("framework.llm.litellm_service._prepare_provider_budget_attempt", new=AsyncMock(return_value=None)),
        patch("framework.llm.litellm_service.enqueue_outbox", new=AsyncMock()),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.llm.litellm_service.start_span"),
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        with pytest.raises(LLMProtocolError, match="public assistant text"):
            await service.create_chat_completion(
                messages=[{"role": "user", "content": "hi"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=False,
                tools=tools,
                tenant_id="tenant-123",
            )


@pytest.mark.parametrize("request_timeout", [True, False, 0, -1, float("nan"), float("inf")])
def test_resolve_request_timeout_rejects_invalid_values(request_timeout):
    from framework.llm.litellm_service import _resolve_request_timeout

    with pytest.raises(ValueError, match="positive finite number"):
        _resolve_request_timeout(60, request_timeout)


@pytest.mark.asyncio
async def test_streaming_chat_completion_aclose_releases_llm_slot_before_iteration(service):
    async def _fake_stream():
        if False:
            yield SimpleNamespace(choices=[])

    async def _acquire_available_slot() -> None:
        await asyncio.wait_for(service._llm_semaphore.acquire(), timeout=0.05)
        service._llm_semaphore.release()

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=_fake_stream())
        stream = await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=True,
        )

        mock_litellm.acompletion.assert_awaited_once()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(service._llm_semaphore.acquire(), timeout=0.01)
        await stream.aclose()
        await _acquire_available_slot()


@pytest.mark.asyncio
async def test_lazy_provider_stream_is_primed_before_open_returns():
    """Provider-open timing must include adapters that defer HTTP until iteration."""
    from framework.llm.litellm_service import _prime_async_stream

    started = False

    async def _lazy_stream():
        nonlocal started
        started = True
        yield "first"
        yield "second"

    primed = await _prime_async_stream(_lazy_stream())

    assert started is True
    assert [chunk async for chunk in primed] == ["first", "second"]


@pytest.mark.asyncio
async def test_streaming_tool_call_deltas_join_once_for_llmobs(service):
    async def _fake_stream():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id="call_1",
                                function=SimpleNamespace(name="get_", arguments='{"city":'),
                            )
                        ]
                    )
                )
            ]
        )
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id=None,
                                function=SimpleNamespace(name="weather", arguments='"Paris"}'),
                            )
                        ]
                    )
                )
            ]
        )

    build_output_data = MagicMock(return_value=[])
    wrapped = service._wrap_stream_with_metrics(
        stream_generator=_fake_stream(),
        messages=[],
        model="openai/gpt-5.4",
        context=None,
        stream=True,
        llmobs_span=SimpleNamespace(span=SimpleNamespace()),
    )

    with (
        patch("framework.llm.litellm_service._record_llm_usage_event", new_callable=AsyncMock),
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
        patch("framework.llm.litellm_service.build_output_data", build_output_data),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.finish_llm_span"),
    ):
        async for _ in wrapped:
            pass

    tool_calls = build_output_data.call_args.kwargs["tool_calls"]
    assert tool_calls == [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "weather", "arguments": '{"city":"Paris"}'},
        }
    ]


@pytest.mark.asyncio
async def test_streaming_cost_drift_bills_requested_model_floor(service):
    fake_breakdown = {
        "input_cost_usd": 0.01,
        "output_cost_usd": 0.02,
        "cached_cost_usd": 0.003,
        "cache_write_cost_usd": 0.004,
        "total_cost_usd": 0.037,
        "pricing_version": "test-pricing",
        "pricing_basis": {"model_name": "openai/gpt-5.4", "pricing_version": "test-pricing"},
    }

    async def _fake_stream():
        yield SimpleNamespace(
            model="openai/gpt-5.4-provider-drift",
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
            choices=[SimpleNamespace(delta=SimpleNamespace(content="hi"))],
        )

    def _compute_cost(**kwargs):
        if kwargs["model_name"] == "openai/gpt-5.4-provider-drift":
            raise KeyError("missing provider drift")
        assert kwargs["model_name"] == "openai/gpt-5.4"
        return fake_breakdown

    wrapped = service._wrap_stream_with_metrics(
        stream_generator=_fake_stream(),
        messages=[],
        model="openai/gpt-5.4",
        context=None,
        stream=True,
        tenant_id="tenant-123",
    )

    with (
        patch("framework.llm.litellm_service.compute_cost", side_effect=_compute_cost) as compute_cost,
        patch("framework.llm.litellm_service._record_llm_usage_event", new_callable=AsyncMock) as usage_event,
        patch("framework.llm.litellm_service._emit_llm_histograms_async") as emit_metrics,
    ):
        chunks = [chunk async for chunk in wrapped]

    assert len(chunks) == 1
    assert [call.kwargs["model_name"] for call in compute_cost.call_args_list] == [
        "openai/gpt-5.4-provider-drift",
        "openai/gpt-5.4",
    ]
    usage_payload = usage_event.await_args.kwargs
    assert usage_payload["total_cost_usd"] == pytest.approx(0.037)
    assert usage_payload["pricing_basis"]["cost_accounting_fallback"] == "requested_model_floor"
    assert usage_payload["pricing_basis"]["unpriced_provider_model_name"] == "openai/gpt-5.4-provider-drift"
    assert emit_metrics.call_args.kwargs["counters"] == {"llm.cost_accounting.failed": 1}


@pytest.mark.asyncio
async def test_streaming_fallback_counts_output_tokens_when_no_provider_usage(service):
    """When a stream reports no provider usage object, the tiktoken fallback
    must count both prompt and completion tokens so output cost is recorded —
    counting input alone silently zeroes the entire turn's output spend.
    """
    fake_breakdown = {
        "input_cost_usd": 0.01,
        "output_cost_usd": 0.02,
        "cached_cost_usd": 0.0,
        "cache_write_cost_usd": 0.0,
        "total_cost_usd": 0.03,
        "pricing_version": "test-pricing",
        "pricing_basis": {"model_name": "openai/gpt-5.4", "pricing_version": "test-pricing"},
    }

    async def _fake_stream():
        # No `usage` attribute anywhere → forces the tiktoken fallback path.
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="hello world answer"))])

    def _token_counter(*, model, messages=None, text=None):
        if messages is not None:
            return 11
        return 7  # completion text token count

    wrapped = service._wrap_stream_with_metrics(
        stream_generator=_fake_stream(),
        messages=[{"role": "user", "content": "hi"}],
        model="openai/gpt-5.4",
        context=None,
        stream=True,
        tenant_id="tenant-123",
    )

    with (
        patch("framework.llm.litellm_service._litellm_token_counter", side_effect=_token_counter),
        patch("framework.llm.litellm_service.compute_cost", return_value=fake_breakdown),
        patch("framework.llm.litellm_service._record_llm_usage_event", new_callable=AsyncMock) as usage_event,
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
    ):
        async for _ in wrapped:
            pass

    usage_payload = usage_event.await_args.kwargs
    assert usage_payload["input_tokens"] == 11
    assert usage_payload["output_tokens"] == 7
    assert usage_payload["output_cost_usd"] == pytest.approx(0.02)
    assert usage_payload["total_cost_usd"] == pytest.approx(0.03)


@pytest.mark.asyncio
async def test_streaming_fallback_token_counting_failure_surfaces_on_completed_turn(service):
    """A completed turn whose fallback token count raises must not be booked
    silently as zero-cost — the failure is surfaced as StreamTokenCountingError.
    """
    from framework.llm.litellm_service import StreamTokenCountingError

    async def _fake_stream():
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="answer"))])

    def _boom(*, model, messages=None, text=None):
        raise ValueError("tiktoken exploded")

    wrapped = service._wrap_stream_with_metrics(
        stream_generator=_fake_stream(),
        messages=[{"role": "user", "content": "hi"}],
        model="openai/gpt-5.4",
        context=None,
        stream=True,
        tenant_id="tenant-123",
    )

    with (
        patch("framework.llm.litellm_service._litellm_token_counter", side_effect=_boom),
        patch("framework.llm.litellm_service._record_llm_usage_event", new_callable=AsyncMock),
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
        pytest.raises(StreamTokenCountingError),
    ):
        async for _ in wrapped:
            pass


@pytest.mark.asyncio
async def test_stream_wrapper_closes_underlying_iterator_on_early_close(service):
    """Closing the wrapper before exhaustion must close the provider iterator."""

    class CloseAwareStream:
        def __init__(self) -> None:
            self.closed = False
            self._sent = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self._sent:
                raise StopAsyncIteration
            self._sent = True
            return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="hi"))])

        async def aclose(self) -> None:
            self.closed = True

    upstream = CloseAwareStream()
    wrapped = service._wrap_stream_with_metrics(
        stream_generator=upstream,
        messages=[],
        model="openai/gpt-5.4",
        context=None,
        stream=True,
    )

    with (
        patch("framework.llm.litellm_service._record_llm_usage_event", new_callable=AsyncMock),
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
    ):
        chunk = await anext(wrapped)
        assert chunk.choices[0].delta.content == "hi"
        await wrapped.aclose()

    assert upstream.closed is True


# ---------------------------------------------------------------------------
# 2. Message normalization skips copy when messages already valid (fast-path)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_normalization_fast_path_skips_when_already_valid(service):
    """When all messages are dicts with string roles and no name on non-user,
    the fast-path should still produce correct messages passed to acompletion."""
    messages = [
        {"role": "system", "content": "You are helpful."},
        {"role": "user", "content": "hello"},
    ]

    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        result = await service.create_chat_completion(
            messages=messages,
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=False,
        )

    # The response should be the fake one
    assert result is fake_response
    # acompletion should have been called with messages containing the same roles
    call_kwargs = mock_litellm.acompletion.call_args
    passed_messages = call_kwargs.kwargs.get("messages") or call_kwargs[1].get("messages")
    assert passed_messages[0]["role"] == "system"
    assert passed_messages[1]["role"] == "user"


@pytest.mark.asyncio
async def test_anthropic_history_cache_sees_runtime_context_marker_before_dispatch_strip(service):
    """The provider path must skip the request-scoped suffix before choosing the
    latest stable history cache breakpoint, then strip the marker before
    dispatch.
    """
    from framework.models.enums import ACTIVE_TURN_RUNTIME_CONTEXT_KEY

    model = "anthropic/claude-sonnet-4-5-20250929"
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "research this"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}],
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "content": "small result",
            CACHED_TOOL_RESULT_KEY: {"cache_id": "cr_summary123"},
        },
        {"role": "system", "content": "request-scoped runtime context", ACTIVE_TURN_RUNTIME_CONTEXT_KEY: True},
    ]
    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="done", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.llm.litellm_service._record_llm_usage_event", new_callable=AsyncMock),
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=SimpleNamespace(params={})),
        ),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
    ):
        mock_litellm.get_supported_openai_params.return_value = ["temperature", "stream"]
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)

        await service.create_chat_completion(
            messages=messages,
            model=model,
            temperature=0.7,
            stream=False,
            _resolved_model=SimpleNamespace(model=model),
            _model_pricing_checked=True,
        )

    dispatched_messages = mock_litellm.acompletion.call_args.kwargs["messages"]
    assert all(ACTIVE_TURN_RUNTIME_CONTEXT_KEY not in message for message in dispatched_messages)
    assert all(CACHED_TOOL_RESULT_KEY not in message for message in dispatched_messages)
    assert dispatched_messages[3]["content"][0]["text"] == "small result"
    assert dispatched_messages[3]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert isinstance(dispatched_messages[4]["content"], str)


# ---------------------------------------------------------------------------
# 3. Message normalization converts Enum roles to strings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_normalization_converts_enum_roles():
    """Enum roles (e.g., from Pydantic models) are converted to string values."""
    from framework.llm.litellm_service import LiteLLMService

    class Role(Enum):
        USER = "user"
        ASSISTANT = "assistant"

    messages = [
        {"role": Role.USER, "content": "hello"},
    ]

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-5.4"
    svc.request_timeout = 60
    svc.enable_token_counting = True
    svc.enable_cost_tracking = True
    svc.enable_overhead_monitoring = False
    svc._tenant_llm_service = None
    svc._llm_semaphore = asyncio.BoundedSemaphore(1)

    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
        usage=SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=5,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=2),
        ),
    )

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await svc.create_chat_completion(
            messages=messages,
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=False,
        )

    call_kwargs = mock_litellm.acompletion.call_args
    passed_messages = call_kwargs.kwargs.get("messages") or call_kwargs[1].get("messages")
    assert passed_messages[0]["role"] == "user"


# ---------------------------------------------------------------------------
# 4. Message normalization strips 'name' from non-user roles
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_normalization_strips_name_from_non_user_roles():
    """'name' field is stripped from system/assistant messages before provider calls."""
    from framework.llm.litellm_service import LiteLLMService

    messages = [
        {"role": "system", "content": "system prompt", "name": "should_be_stripped"},
        {"role": "user", "content": "hello", "name": "should_stay"},
    ]

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-5.4"
    svc.request_timeout = 60
    svc.enable_token_counting = True
    svc.enable_cost_tracking = True
    svc.enable_overhead_monitoring = False
    svc._tenant_llm_service = None
    svc._llm_semaphore = asyncio.BoundedSemaphore(1)

    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await svc.create_chat_completion(
            messages=messages,
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=False,
        )

    call_kwargs = mock_litellm.acompletion.call_args
    passed_messages = call_kwargs.kwargs.get("messages") or call_kwargs[1].get("messages")
    system_msg = passed_messages[0]
    user_msg = passed_messages[1]
    assert "name" not in system_msg
    assert user_msg.get("name") == "should_stay"


# ---------------------------------------------------------------------------
# 5. Invalid message (not a dict) raises ValueError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invalid_message_not_dict_raises(service):
    with pytest.raises(ValueError, match="must be a dictionary"):
        await service.create_chat_completion(
            messages=["not a dict"],  # type: ignore
            model="openai/gpt-5.4",
            temperature=0.7,
        )


# ---------------------------------------------------------------------------
# 6. Missing role raises ValueError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_role_raises(service):
    with pytest.raises(ValueError, match="missing required 'role' field"):
        await service.create_chat_completion(
            messages=[{"content": "no role"}],
            model="openai/gpt-5.4",
            temperature=0.7,
        )


@pytest.mark.asyncio
async def test_invalid_chat_message_does_not_reserve_budget(service):
    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4")),
        ),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ) as reserve,
        pytest.raises(ValueError, match="missing required 'role' field"),
    ):
        await service.create_chat_completion(
            messages=[{"content": "no role"}],
            model="openai/gpt-5.4",
            tenant_id="tenant-a",
            temperature=0.7,
        )

    reserve.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_responses_message_does_not_reserve_budget(service):
    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4")),
        ),
        patch.object(service, "_supports_previous_response_id", return_value=True),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ) as reserve,
        pytest.raises(ValueError, match="missing required 'role' field"),
    ):
        await service.create_response(
            messages=[{"content": "no role"}],
            model="openai/gpt-5.4",
            tenant_id="tenant-a",
            temperature=0.7,
        )

    reserve.assert_not_awaited()


@pytest.mark.asyncio
async def test_responses_rejects_arbitrary_enum_role_before_reserving_budget(service):
    class Role(str, Enum):
        USER = "user"

    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4")),
        ),
        patch.object(service, "_supports_previous_response_id", return_value=True),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ) as reserve,
        pytest.raises(ValueError, match="role must be one of"),
    ):
        await service.create_response(
            messages=[{"role": Role.USER, "content": "hello"}],
            model="openai/gpt-5.4",
            tenant_id="tenant-a",
            temperature=0.7,
        )

    reserve.assert_not_awaited()


# ---------------------------------------------------------------------------
# 7. JSON response_format prepends guardrail system message
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_json_response_format_prepends_guardrail():
    """When response_format is json_object, a guardrail system message is prepended."""
    from framework.llm.litellm_service import LiteLLMService

    messages = [{"role": "user", "content": "give me json"}]

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-5.4"
    svc.request_timeout = 60
    svc.enable_token_counting = True
    svc.enable_cost_tracking = True
    svc.enable_overhead_monitoring = False
    svc._tenant_llm_service = None
    svc._llm_semaphore = asyncio.BoundedSemaphore(1)

    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="{}", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await svc.create_chat_completion(
            messages=messages,
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=False,
            response_format={"type": "json_object"},
        )

    call_kwargs = mock_litellm.acompletion.call_args
    passed_messages = call_kwargs.kwargs.get("messages") or call_kwargs[1].get("messages")
    assert passed_messages[0]["role"] == "system"
    assert "JSON" in passed_messages[0]["content"]
    assert passed_messages[1]["role"] == "user"


@pytest.mark.asyncio
async def test_json_response_format_preserves_first_anthropic_system_cache_slot(service):
    messages = [
        {"role": "system", "content": "durable tenant prompt"},
        {"role": "user", "content": "give me json"},
    ]
    service.enable_cost_tracking = False

    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="{}", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await service.create_chat_completion(
            messages=messages,
            model="anthropic/claude-sonnet-4-5-20250929",
            temperature=0.7,
            stream=False,
            response_format={"type": "json_object"},
        )

    call_kwargs = mock_litellm.acompletion.call_args
    passed_messages = call_kwargs.kwargs.get("messages") or call_kwargs[1].get("messages")
    assert passed_messages[0]["role"] == "system"
    assert passed_messages[1]["role"] == "system"
    assert "JSON" in passed_messages[1]["content"]
    assert passed_messages[2]["role"] == "user"


@pytest.mark.asyncio
async def test_json_schema_response_format_rejects_unsupported_model(service):
    service.enable_cost_tracking = False
    with (
        pytest.raises(ValueError, match="does not support strict json_schema response_format"),
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="deepseek/deepseek-chat")),
        ),
    ):
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="deepseek/deepseek-chat",
            temperature=0.7,
            stream=False,
            response_format={"type": "json_schema", "json_schema": {"name": "answer", "schema": {}}},
        )


def test_required_response_format_is_not_silently_stripped():
    with (
        patch("framework.llm.litellm_service.litellm.get_supported_openai_params", return_value=["temperature"]),
        pytest.raises(ValueError, match="does not support required LiteLLM parameter.*response_format"),
    ):
        _preflight_litellm_params(
            {"response_format": {"type": "json_schema"}},
            model_name="openai/gpt-5.4",
            required_params=frozenset({"response_format"}),
        )


@pytest.mark.parametrize(
    "supported_params",
    [None, {"response_format": True}],
)
def test_required_response_format_rejects_unverifiable_litellm_support(supported_params):
    with (
        patch("framework.llm.litellm_service.litellm.get_supported_openai_params", return_value=supported_params),
        pytest.raises(ValueError, match="Could not verify required LiteLLM parameters"),
    ):
        _preflight_litellm_params(
            {"response_format": {"type": "json_schema"}},
            model_name="openai/gpt-5.4",
            required_params=frozenset({"response_format"}),
        )


def test_required_response_format_rejects_litellm_support_lookup_failure():
    with (
        patch(
            "framework.llm.litellm_service.litellm.get_supported_openai_params",
            side_effect=RuntimeError("registry unavailable"),
        ),
        pytest.raises(ValueError, match="Could not verify required LiteLLM parameters"),
    ):
        _preflight_litellm_params(
            {"response_format": {"type": "json_schema"}},
            model_name="openai/gpt-5.4",
            required_params=frozenset({"response_format"}),
        )


async def _chat_completion_request(
    service,
    resolved_model: str,
    *,
    supported_params: list[str] | None = None,
    top_p: float | None = 0.8,
) -> tuple[dict, list[tuple[str, list[str] | None]]]:
    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )
    safe_increment_calls: list[tuple[str, list[str] | None]] = []

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model=resolved_model)),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=SimpleNamespace(params={})),
        ),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch(
            "framework.observability.metrics.safe_increment",
            side_effect=lambda metric, tags=None: safe_increment_calls.append((metric, tags)),
        ),
    ):
        mock_litellm.get_supported_openai_params.return_value = supported_params or [
            "top_p",
            "max_tokens",
            "temperature",
            "stream",
        ]
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model=resolved_model,
            temperature=0.7,
            stream=False,
            top_p=top_p,
            frequency_penalty=0.5,
            seed=123,
            reasoning_effort="none",
        )

    return mock_litellm.acompletion.call_args.kwargs, safe_increment_calls


@pytest.mark.asyncio
async def test_unsupported_litellm_params_are_stripped_and_metered(service):
    call_kwargs, safe_increment_calls = await _chat_completion_request(
        service,
        "anthropic/claude-sonnet-4-6",
    )

    assert call_kwargs["top_p"] == 0.8
    assert "frequency_penalty" not in call_kwargs
    assert "seed" not in call_kwargs
    assert ("llm.param_dropped", ["param:frequency_penalty", "provider:anthropic"]) in safe_increment_calls
    assert ("llm.param_dropped", ["param:seed", "provider:anthropic"]) in safe_increment_calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("resolved_model", "expected_top_p"),
    [
        ("anthropic/claude-sonnet-4-6", 0.8),
        ("openai/gpt-5.4", None),
        ("openai/gpt-5.5", None),
    ],
)
async def test_chat_completion_honors_code_owned_top_p_support(
    service,
    resolved_model,
    expected_top_p,
):
    call_kwargs, safe_increment_calls = await _chat_completion_request(service, resolved_model)

    if expected_top_p is None:
        assert "top_p" not in call_kwargs
        assert ("llm.param_dropped", ["param:top_p", "provider:openai"]) in safe_increment_calls
    else:
        assert call_kwargs["top_p"] == expected_top_p
        assert ("llm.param_dropped", ["param:top_p", "provider:openai"]) not in safe_increment_calls


@pytest.mark.asyncio
async def test_chat_completion_leaves_top_p_unset_when_no_override_is_requested(service):
    call_kwargs, safe_increment_calls = await _chat_completion_request(
        service,
        "openai/gpt-5.4-nano",
        top_p=None,
    )

    assert "top_p" not in call_kwargs
    assert ("llm.param_dropped", ["param:top_p", "provider:openai"]) not in safe_increment_calls


@pytest.mark.asyncio
async def test_chat_capability_set_disables_only_unsupported_sampling_parameter(service):
    call_kwargs, safe_increment_calls = await _chat_completion_request(
        service,
        "openai/gpt-5.4",
        supported_params=[
            "top_p",
            "max_tokens",
            "temperature",
            "frequency_penalty",
            "presence_penalty",
            "stream",
        ],
    )

    assert "top_p" not in call_kwargs
    assert call_kwargs["temperature"] == 0.7
    assert call_kwargs["frequency_penalty"] == 0.5
    assert ("llm.param_dropped", ["param:top_p", "provider:openai"]) in safe_increment_calls
    assert ("llm.param_dropped", ["param:frequency_penalty", "provider:openai"]) not in safe_increment_calls


@pytest.mark.asyncio
async def test_anthropic_reasoning_effort_sets_reasoning_and_drops_temperature(service):
    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="anthropic/claude-sonnet-4-5-20250929")),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=SimpleNamespace(params={})),
        ),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
    ):
        mock_litellm.get_supported_openai_params.return_value = [
            "temperature",
            "stream",
            "reasoning_effort",
        ]
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="anthropic/claude-sonnet-4-5-20250929",
            temperature=0.3,
            stream=False,
            reasoning_effort="medium",
        )

    call_kwargs = mock_litellm.acompletion.call_args.kwargs
    assert call_kwargs["reasoning_effort"] == "medium"
    assert "temperature" not in call_kwargs


@pytest.mark.asyncio
async def test_sub_agent_no_reasoning_effort_does_not_default_to_low(service):
    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="anthropic/claude-sonnet-4-5-20250929")),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=SimpleNamespace(params={})),
        ),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
    ):
        mock_litellm.get_supported_openai_params.return_value = [
            "temperature",
            "stream",
            "reasoning_effort",
        ]
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="anthropic/claude-sonnet-4-5-20250929",
            temperature=0.3,
            stream=False,
            execution_role="sub_agent",
        )

    call_kwargs = mock_litellm.acompletion.call_args.kwargs
    assert "reasoning_effort" not in call_kwargs


@pytest.mark.asyncio
async def test_unknown_anthropic_model_rejects_explicit_reasoning_effort_before_reservation(service):
    mock_reserve = AsyncMock()

    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="anthropic/claude-future-4-9")),
        ),
        patch("framework.llm.litellm_service.check_and_reserve_tenant_capacity", new=mock_reserve),
        pytest.raises(ValueError, match="requires a registered Anthropic model spec"),
    ):
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="anthropic/claude-future-4-9",
            temperature=0.3,
            stream=False,
            reasoning_effort="medium",
        )

    mock_reserve.assert_not_awaited()


@pytest.mark.asyncio
async def test_anthropic_adaptive_thinking_mechanism_is_observable(service):
    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span") as mock_annotate_llmobs_span,
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.llm.litellm_service.start_span") as mock_start_span,
        patch("framework.observability.metrics.MetricsClient.get"),
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="anthropic/claude-opus-4-8")),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=SimpleNamespace(params={})),
        ),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
    ):
        mock_litellm.get_supported_openai_params.return_value = [
            "stream",
            "reasoning_effort",
        ]
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="anthropic/claude-opus-4-8",
            temperature=0.3,
            top_p=0.8,
            stream=False,
            reasoning_effort="medium",
        )

    call_kwargs = mock_litellm.acompletion.call_args.kwargs
    metadata_values = [call.kwargs.get("metadata", {}) for call in mock_annotate_llmobs_span.call_args_list]
    tag_values = [call.kwargs.get("tags", {}) for call in mock_annotate_llmobs_span.call_args_list]
    assert "temperature" not in call_kwargs
    assert "top_p" not in call_kwargs
    assert mock_start_span.call_args.kwargs["tags"]["llm.thinking_mechanism"] == "adaptive"
    assert mock_start_span.call_args.kwargs["tags"]["llm.omitted_sampling_params"] == "temperature,top_p"
    assert mock_start_span.call_args.kwargs["tags"]["llm.sampling_omission_reason"] == "model_capability"
    assert any(metadata.get("thinking_mechanism") == "adaptive" for metadata in metadata_values)
    assert any(metadata.get("omitted_sampling_params") == ["temperature", "top_p"] for metadata in metadata_values)
    assert any(metadata.get("sampling_omission_reason") == "model_capability" for metadata in metadata_values)
    assert any(tags.get("llm.thinking_mechanism") == "adaptive" for tags in tag_values)
    assert any(tags.get("llm.omitted_sampling_params") == "temperature,top_p" for tags in tag_values)
    assert any(tags.get("llm.sampling_omission_reason") == "model_capability" for tags in tag_values)


# ---------------------------------------------------------------------------
# 8. Temperature normalization is applied
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_temperature_normalization_applied():
    """normalize_llm_parameters is called and its output used for the request."""
    from framework.llm.litellm_service import LiteLLMService

    messages = [{"role": "user", "content": "hello"}]

    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-5.4"
    svc.request_timeout = 60
    svc.enable_token_counting = True
    svc.enable_cost_tracking = True
    svc.enable_overhead_monitoring = False
    svc._tenant_llm_service = None
    svc._llm_semaphore = asyncio.BoundedSemaphore(1)

    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )

    def _normalize(_model_name, **params):
        params["temperature"] = 0.42  # Override temperature
        return params

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=_normalize),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await svc.create_chat_completion(
            messages=messages,
            model="openai/gpt-5.4",
            temperature=0.9,
            stream=False,
        )

    call_kwargs = mock_litellm.acompletion.call_args
    assert call_kwargs.kwargs.get("temperature") == 0.42


@pytest.mark.asyncio
async def test_non_stream_completion_enqueues_usage_event(service):
    """Successful non-stream calls enqueue durable usage and release budget reservations."""
    from framework.context.tool_context import current_auth_principal
    from framework.llm.litellm_service import _BudgetReservationBundle
    from framework.utils.async_tasks import drain_background_tasks
    from tests.fixtures.principals import authenticated_principal_fixture

    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
        usage=SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=5,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=2),
        ),
        service_tier="default",
    )
    fake_breakdown = {
        "input_cost_usd": 0.01,
        "output_cost_usd": 0.02,
        "cached_cost_usd": 0.003,
        "cache_write_cost_usd": 0.004,
        "total_cost_usd": 0.037,
        "pricing_version": "test-pricing",
        "pricing_basis": {"model_name": "openai/gpt-5.4", "pricing_version": "test-pricing"},
    }

    @contextlib.asynccontextmanager
    async def fake_tenant_context(_tenant_id: str):
        yield

    principal_token = current_auth_principal.set(
        authenticated_principal_fixture(user_id="auth0|alice", tenant_name="tenant-123")
    )
    try:
        with (
            patch("framework.llm.litellm_service.litellm") as mock_litellm,
            patch("framework.database.connection.tenant_context", fake_tenant_context),
            patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
            patch(
                "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
                new=AsyncMock(return_value=SimpleNamespace(params={})),
            ),
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4")),
            ),
            patch("framework.llm.litellm_service.compute_cost", return_value=fake_breakdown) as compute_cost,
            patch(
                "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
                new=AsyncMock(return_value=_BudgetReservationBundle()),
            ),
            patch("framework.llm.litellm_service._prepare_provider_budget_attempt", new=AsyncMock(return_value=None)),
            patch("framework.llm.litellm_service.enqueue_outbox", new=AsyncMock()) as enqueue,
            patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
            patch("framework.llm.litellm_service.finish_llm_span"),
            patch("framework.llm.litellm_service.annotate_llmobs_span"),
            patch("framework.llm.litellm_service.annotation_context"),
            patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
            patch("framework.llm.litellm_service.build_input_data", return_value=[]),
            patch("framework.llm.litellm_service.start_span"),
            patch("framework.llm.litellm_service._emit_llm_histograms_async") as emit_metrics,
            patch("framework.observability.metrics.MetricsClient.get"),
        ):
            mock_litellm.acompletion = AsyncMock(return_value=fake_response)
            result = await service.create_chat_completion(
                messages=[{"role": "user", "content": "hello"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=False,
                tenant_id="tenant-123",
                service_tier="priority",
            )
            await drain_background_tasks(timeout=1.0)
    finally:
        current_auth_principal.reset(principal_token)

    assert result is fake_response
    emitted_histograms = [call.kwargs["histograms"] for call in emit_metrics.call_args_list]
    assert any("llm.completion_seconds" in histograms for histograms in emitted_histograms)
    assert all("llm.ttft_seconds" not in histograms for histograms in emitted_histograms)
    from tests.fixtures.principals import canonical_test_user_id

    alice_user_id = canonical_test_user_id("auth0|alice")
    enqueue.assert_awaited_once()
    handler_name, payload = enqueue.await_args.args
    assert handler_name == "record_llm_usage"
    assert payload["tenant_name"] == "tenant-123"
    assert payload["user_id"] == alice_user_id
    assert payload["principal_type"] == "human"
    assert payload["provider"] == "openai"
    assert payload["model_name"] == "openai/gpt-5.4"
    assert payload["input_tokens"] == 10
    assert payload["output_tokens"] == 5
    assert payload["reasoning_tokens"] == 2
    assert payload["input_cost_usd"] == pytest.approx(0.01)
    assert payload["cached_cost_usd"] == pytest.approx(0.003)
    assert payload["cache_write_cost_usd"] == pytest.approx(0.004)
    assert payload["total_cost_usd"] == pytest.approx(0.037)
    assert payload["pricing_version"] == "test-pricing"
    assert payload["pricing_basis"]["requested_service_tier"] == "priority"
    assert payload["pricing_basis"]["actual_service_tier"] == "default"
    assert payload["pricing_basis"]["provider_reported_service_tier"] == "default"
    assert payload["pricing_basis"]["service_tier_source"] == "provider"
    assert payload["success"] is True
    assert compute_cost.call_args.kwargs["service_tier"] == "default"


@pytest.mark.asyncio
async def test_non_stream_completion_pricing_drift_bills_requested_model_floor(service):
    fake_response = SimpleNamespace(
        model="openai/gpt-5.4-provider-drift",
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )
    fallback_breakdown = {
        "input_cost_usd": 0.01,
        "output_cost_usd": 0.02,
        "cached_cost_usd": 0.003,
        "cache_write_cost_usd": 0.004,
        "total_cost_usd": 0.037,
        "pricing_version": "test-pricing",
        "pricing_basis": {"model_name": "openai/gpt-5.4", "pricing_version": "test-pricing"},
    }

    def _compute_cost(**kwargs):
        if kwargs["model_name"] == "openai/gpt-5.4":
            return fallback_breakdown
        raise KeyError("provider model drift")

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4")),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=SimpleNamespace(params={})),
        ),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=SimpleNamespace(has_reservations=False)),
        ),
        patch("framework.llm.litellm_service._prepare_provider_budget_attempt", new=AsyncMock(return_value=None)),
        patch("framework.llm.litellm_service.compute_cost", side_effect=_compute_cost),
        patch("framework.llm.litellm_service._record_llm_usage_event", new_callable=AsyncMock) as usage_event,
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.llm.litellm_service.start_span"),
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=False,
            tenant_id="tenant-123",
        )

    usage_event.assert_awaited_once()
    usage_payload = usage_event.await_args.kwargs
    assert usage_payload["success"] is True
    assert usage_payload["total_cost_usd"] == pytest.approx(0.037)
    assert usage_payload["pricing_basis"]["cost_accounting_fallback"] == "requested_model_floor"
    assert usage_payload["pricing_basis"]["unpriced_provider_model_name"] == "openai/gpt-5.4-provider-drift"


@pytest.mark.asyncio
async def test_non_stream_completion_prices_openai_snapshot_alias_and_records_canonical_model(service):
    """Provider-style dated OpenAI model IDs should pass pricing preflight and group usage canonically."""
    from framework.utils.async_tasks import drain_background_tasks

    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=1000),
    )
    snapshot_model = "gpt-5.4-mini-2026-03-17"
    scoped_tenants: list[str] = []

    @contextlib.asynccontextmanager
    async def fake_tenant_context(tenant_id: str):
        scoped_tenants.append(tenant_id)
        yield

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.database.connection.tenant_context", fake_tenant_context),
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model=snapshot_model)),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=SimpleNamespace(params={})),
        ),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=SimpleNamespace(has_reservations=False)),
        ),
        patch("framework.llm.litellm_service._prepare_provider_budget_attempt", new=AsyncMock(return_value=None)),
        patch("framework.llm.litellm_service.enqueue_outbox", new=AsyncMock()) as enqueue,
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.llm.litellm_service.start_span"),
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        result = await service.create_chat_completion(
            messages=[{"role": "user", "content": "hello"}],
            model=snapshot_model,
            temperature=0.7,
            stream=False,
            tenant_id="tenant-123",
        )
        await drain_background_tasks(timeout=1.0)

    assert result is fake_response
    enqueue.assert_awaited_once()
    assert scoped_tenants == ["tenant-123"]
    payload = enqueue.await_args.args[1]
    assert payload["model_name"] == "openai/gpt-5.4-mini"
    assert payload["provider"] == "openai"
    assert payload["total_cost_usd"] == pytest.approx(0.00525, abs=1e-10)
    assert payload["pricing_basis"]["model_name"] == "openai/gpt-5.4-mini"


@pytest.mark.asyncio
async def test_non_stream_completion_cost_uses_effective_service_tier_for_unsupported_provider(service, monkeypatch):
    """Audit data must reflect the tier actually sent to the provider."""
    # Pin the cache TTL so the cache_write_ttl assertion is deterministic
    # regardless of ambient env (the default is 5m as of #509).
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1h")
    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="hi", tool_calls=None))],
        usage=SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=5,
            prompt_tokens_details=SimpleNamespace(cache_creation_tokens=4),
        ),
    )
    fake_breakdown = {
        "input_cost_usd": 0.01,
        "output_cost_usd": 0.02,
        "cached_cost_usd": 0.0,
        "cache_write_cost_usd": 0.0,
        "total_cost_usd": 0.03,
        "pricing_version": "test-pricing",
        "pricing_basis": {"model_name": "anthropic/claude-sonnet-4-20250514"},
    }

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=SimpleNamespace(params={})),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="anthropic/claude-sonnet-4-20250514")),
        ),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch("framework.llm.litellm_service._prepare_provider_budget_attempt", new=AsyncMock(return_value=None)),
        patch("framework.llm.litellm_service.compute_cost", return_value=fake_breakdown) as compute_cost,
        patch("framework.llm.litellm_service.enqueue_outbox", new=AsyncMock()),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.llm.litellm_service.start_span"),
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=fake_response)
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hello"}],
            model="anthropic/claude-sonnet-4-20250514",
            temperature=0.7,
            stream=False,
            tenant_id="tenant-123",
            service_tier="priority",
        )

    assert "service_tier" not in mock_litellm.acompletion.call_args.kwargs
    usage_cost_call = next(
        call.kwargs for call in compute_cost.call_args_list if call.kwargs.get("cache_write_tokens") == 4
    )
    assert usage_cost_call["service_tier"] is None
    assert usage_cost_call["cache_write_ttl"] == "1h"


@pytest.mark.asyncio
async def test_create_chat_completion_releases_budget_when_credential_resolution_fails(service):
    from framework.llm.litellm_service import _BudgetReservationBundle

    context = SimpleNamespace(user_id="auth0|alice")
    with (
        _authenticated_user("auth0|alice", "tenant-123"),
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4")),
        ),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(side_effect=RuntimeError("key lookup failed")),
        ),
        pytest.raises(RuntimeError, match="key lookup failed"),
    ):
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hello"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=False,
            tenant_id="tenant-123",
            context=context,
        )


def test_usage_agent_name_ignores_generic_event_metadata():
    """Usage attribution should only use explicit agent names, not UI labels."""
    from framework.llm.litellm_service import _resolve_usage_agent_name
    from framework.models.executable import EventMetadata, ExecutionContext

    generic_context = ExecutionContext(
        call_id="call-1",
        metadata=EventMetadata(display_name="LLM Chat"),
    )
    assert _resolve_usage_agent_name(generic_context) is None

    explicit_context = ExecutionContext(
        call_id="call-2",
        metadata=EventMetadata(additional_data={"agent_name": "MainAgent"}),
    )
    assert _resolve_usage_agent_name(explicit_context) == "MainAgent"
    assert _resolve_usage_agent_name(SimpleNamespace(agent_name="RecordsAgent")) == "RecordsAgent"


# ---------------------------------------------------------------------------
# 9. Budget enforcement raises when exceeded
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_budget_enforcement_blocks_requests_when_recorded_spend_hits_limit():
    """Budget checks should reject requests before any provider call is attempted.

    Raises the typed :class:`TenantBudgetExceeded` exception (not a bare
    ``RuntimeError``) — the FastAPI exception handler in ``app/asgi.py``
    maps that exact type to a structured HTTP 429.
    """
    from framework.llm.litellm_service import TenantBudgetExceeded, check_and_reserve_tenant_capacity

    async def _fake_cap(_tenant_id: str) -> float:
        return 100.0

    async def _fake_recorded_spends(_tenant_id: str, _user_id: str | None) -> tuple[float, float]:
        return 100.0, 0.0

    with (
        patch("framework.llm.litellm_service._tenant_budget_cap", _fake_cap),
        patch("framework.llm.litellm_service._recorded_monthly_usage_spends", _fake_recorded_spends),
        patch(
            "framework.llm.litellm_service._reserve_budget_amount",
            new=AsyncMock(return_value=(False, 100.0, 0.0)),
        ),
        pytest.raises(TenantBudgetExceeded) as excinfo,
    ):
        await check_and_reserve_tenant_capacity("tenant-123")
    assert excinfo.value.tenant_id == "tenant-123"
    assert excinfo.value.current_spend == 100.0
    assert excinfo.value.limit == 100.0


@pytest.mark.asyncio
async def test_record_llm_usage_event_enqueues_inside_explicit_tenant_scope():
    from framework.context.tool_context import set_conversation_id
    from framework.llm.litellm_service import record_llm_usage_event

    scoped_tenants: list[str] = []

    @contextlib.asynccontextmanager
    async def fake_tenant_context(tenant_id: str):
        scoped_tenants.append(tenant_id)
        yield

    set_conversation_id("conv_1")
    try:
        with (
            patch("framework.database.connection.tenant_context", fake_tenant_context),
            patch("framework.llm.litellm_service.enqueue_outbox", new=AsyncMock()) as enqueue,
        ):
            recorded = await record_llm_usage_event(
                tenant_id="tenant-a",
                context=None,
                model="openai/gpt-5.4",
                input_tokens=10,
                output_tokens=5,
                cached_tokens=0,
                cache_write_tokens=0,
                success=True,
            )
    finally:
        set_conversation_id(None)

    assert recorded is True
    assert scoped_tenants == ["tenant-a"]
    enqueue.assert_awaited_once()
    assert enqueue.await_args.args[1]["tenant_name"] == "tenant-a"
    assert enqueue.await_args.args[1]["conversation_id"] == "conv_1"
    assert enqueue.await_args.args[1]["usage_event_key"].startswith("llm_usage_")
    datetime.fromisoformat(enqueue.await_args.args[1]["created_at"])


@pytest.mark.asyncio
async def test_record_llm_usage_event_canonicalizes_lookup_alias_for_model_grouping():
    from framework.llm.litellm_service import record_llm_usage_event

    @contextlib.asynccontextmanager
    async def fake_tenant_context(_tenant_id: str):
        yield

    with (
        patch("framework.database.connection.tenant_context", fake_tenant_context),
        patch("framework.llm.litellm_service.enqueue_outbox", new=AsyncMock()) as enqueue,
    ):
        recorded = await record_llm_usage_event(
            tenant_id="tenant-a",
            context=SimpleNamespace(conversation_id="conv_1", call_id="call_1"),
            model="gpt-5.4-mini-2026-03-17",
            input_tokens=10,
            output_tokens=5,
            cached_tokens=0,
            cache_write_tokens=0,
            total_cost_usd=0.01,
            success=True,
        )

    assert recorded is True
    payload = enqueue.await_args.args[1]
    assert payload["provider"] == "openai"
    assert payload["model_name"] == "openai/gpt-5.4-mini"


@pytest.mark.asyncio
async def test_record_llm_usage_event_rejects_malformed_accounting_payloads():
    from framework.llm.litellm_service import record_llm_usage_event

    common = {
        "tenant_id": "tenant-a",
        "context": SimpleNamespace(conversation_id="conv_1", call_id="call_1"),
        "model": "openai/gpt-5.4",
        "input_tokens": 10,
        "output_tokens": 5,
        "cached_tokens": 0,
        "cache_write_tokens": 0,
        "total_cost_usd": 0.01,
        "success": True,
    }

    with pytest.raises(ValueError, match="input_tokens"):
        await record_llm_usage_event(**{**common, "input_tokens": True})
    with pytest.raises(ValueError, match="total_cost_usd"):
        await record_llm_usage_event(**{**common, "total_cost_usd": "0.01"})
    with pytest.raises(ValueError, match="pricing_basis"):
        await record_llm_usage_event(**{**common, "pricing_basis": []})
    with pytest.raises(ValueError, match="metadata"):
        await record_llm_usage_event(**{**common, "metadata": []})
    with pytest.raises(ValueError, match="success"):
        await record_llm_usage_event(**{**common, "success": 1})
    with pytest.raises(ValueError, match="conversation_id"):
        await record_llm_usage_event(**{**common, "context": SimpleNamespace(conversation_id=" conv_1")})


@pytest.mark.asyncio
async def test_record_llm_usage_event_returns_false_when_durable_enqueue_fails():
    from framework.llm.litellm_service import record_llm_usage_event

    @contextlib.asynccontextmanager
    async def fake_tenant_context(_tenant_id: str):
        yield

    async def fail_enqueue(_handler_name: str, _payload: dict) -> str:
        raise RuntimeError("outbox unavailable")

    with (
        _authenticated_user("auth0|alice", "tenant-a"),
        patch("framework.database.connection.tenant_context", fake_tenant_context),
        patch("framework.llm.litellm_service.enqueue_outbox", new=fail_enqueue),
    ):
        recorded = await record_llm_usage_event(
            tenant_id="tenant-a",
            context=SimpleNamespace(conversation_id="conv_1", call_id="call_1", user_id="auth0|alice"),
            model="openai/gpt-5.4",
            input_tokens=10,
            output_tokens=5,
            cached_tokens=0,
            cache_write_tokens=0,
            total_cost_usd=0.01,
            success=True,
        )

    assert recorded is False


@pytest.mark.asyncio
async def test_record_llm_usage_event_retains_reservation_when_billable_enqueue_fails():
    from framework.llm.litellm_service import (
        LLMUsageAccountingError,
        _BudgetReservation,
        _BudgetReservationBundle,
        _release_budget_reservation_bundle,
        record_llm_usage_event,
    )

    @contextlib.asynccontextmanager
    async def fake_tenant_context(_tenant_id: str):
        yield

    async def fail_enqueue(_handler_name: str, _payload: dict) -> str:
        raise RuntimeError("outbox unavailable")

    reservations = _BudgetReservationBundle(tenant=_BudgetReservation(key="tenant-reservation", amount=1.0))
    with (
        _authenticated_user("auth0|alice", "tenant-a"),
        patch("framework.database.connection.tenant_context", fake_tenant_context),
        patch("framework.llm.litellm_service.enqueue_outbox", new=fail_enqueue),
        pytest.raises(LLMUsageAccountingError, match="could not be durably recorded"),
    ):
        await record_llm_usage_event(
            tenant_id="tenant-a",
            context=SimpleNamespace(user_id="auth0|alice"),
            model="openai/gpt-5.4",
            input_tokens=10,
            output_tokens=5,
            cached_tokens=0,
            cache_write_tokens=0,
            total_cost_usd=0.01,
            success=True,
            budget_reservations=reservations,
        )

    assert reservations.accounting_failed is True
    assert await _release_budget_reservation_bundle(reservations) is True


@pytest.mark.asyncio
async def test_record_llm_usage_event_uses_explicit_zero_cost_reservations_once():
    from framework.llm.litellm_service import _BudgetReservation, _BudgetReservationBundle, record_llm_usage_event

    events: list[str] = []
    reservations = _BudgetReservationBundle(
        tenant=_BudgetReservation(key="tenant-reservation", amount=1.0),
        user=_BudgetReservation(key="user-reservation", amount=1.0),
    )

    async def release_bundle(bundle, **_kwargs) -> bool:
        assert bundle is reservations
        events.append("bundle-release")
        return True

    @contextlib.asynccontextmanager
    async def fake_tenant_context(_tenant_id: str):
        yield

    async def enqueue(_handler_name: str, _payload: dict) -> str:
        events.append("enqueue")
        return "outbox-1"

    with (
        patch("framework.llm.litellm_service._release_budget_reservation_bundle", new=release_bundle),
        patch("framework.database.connection.tenant_context", fake_tenant_context),
        patch("framework.llm.litellm_service.enqueue_outbox", new=enqueue),
    ):
        recorded = await record_llm_usage_event(
            tenant_id="tenant-a",
            context=SimpleNamespace(user_id="auth0|alice"),
            model="openai/gpt-5.4",
            input_tokens=0,
            output_tokens=0,
            cached_tokens=0,
            cache_write_tokens=0,
            total_cost_usd=0.0,
            success=False,
            budget_reservations=reservations,
        )

    assert recorded is True
    assert events == ["bundle-release", "enqueue"]


@pytest.mark.asyncio
async def test_record_llm_usage_event_releases_positive_reservations_after_enqueue():
    from framework.llm.litellm_service import _BudgetReservation, _BudgetReservationBundle, record_llm_usage_event

    events: list[str] = []
    reservations = _BudgetReservationBundle(tenant=_BudgetReservation(key="tenant-reservation", amount=1.0))

    async def release_bundle(bundle, **_kwargs) -> bool:
        assert bundle is reservations
        events.append("release")
        return True

    @contextlib.asynccontextmanager
    async def fake_tenant_context(_tenant_id: str):
        yield

    async def enqueue(_handler_name: str, _payload: dict) -> str:
        events.append("enqueue")
        return "outbox-1"

    with (
        patch("framework.llm.litellm_service._release_budget_reservation_bundle", new=release_bundle),
        patch("framework.database.connection.tenant_context", fake_tenant_context),
        patch("framework.llm.litellm_service.enqueue_outbox", new=enqueue),
    ):
        recorded = await record_llm_usage_event(
            tenant_id="tenant-a",
            context=SimpleNamespace(user_id="auth0|alice"),
            model="openai/gpt-5.4",
            input_tokens=10,
            output_tokens=5,
            cached_tokens=0,
            cache_write_tokens=0,
            total_cost_usd=0.01,
            success=True,
            metadata={"operation": "chat_completion"},
            budget_reservations=reservations,
        )

    assert recorded is True
    assert events == ["enqueue", "release"]


@pytest.mark.asyncio
async def test_tenant_budget_cap_uses_explicit_tenant_scope_on_context_mismatch():
    from framework.llm.litellm_service import _tenant_budget_cap

    scoped_tenants: list[str] = []

    @contextlib.asynccontextmanager
    async def fake_tenant_context(tenant_id: str):
        scoped_tenants.append(tenant_id)
        yield

    async def fake_get_tenant_monthly_cap() -> float:
        return 7.0

    with (
        patch("framework.database.connection.get_current_tenant", return_value="tenant-b"),
        patch("framework.database.connection.tenant_context", fake_tenant_context),
        patch(
            "framework.services.tenant_config_service.get_tenant_monthly_cap",
            fake_get_tenant_monthly_cap,
        ),
    ):
        cap = await _tenant_budget_cap("tenant-a")

    assert cap == pytest.approx(7.0)
    assert scoped_tenants == ["tenant-a"]


@pytest.mark.asyncio
async def test_user_budget_cap_uses_explicit_tenant_scope_on_context_mismatch():
    from framework.llm.litellm_service import _user_budget_cap

    scoped_tenants: list[str] = []

    @contextlib.asynccontextmanager
    async def fake_tenant_context(tenant_id: str):
        scoped_tenants.append(tenant_id)
        yield

    async def fake_get_user_monthly_cap(user_id: str) -> float:
        assert user_id == "auth0|alice"
        return 3.0

    with (
        patch("framework.database.connection.get_current_tenant", return_value="tenant-b"),
        patch("framework.database.connection.tenant_context", fake_tenant_context),
        patch(
            "framework.services.user_budget_service.get_user_monthly_cap",
            fake_get_user_monthly_cap,
        ),
    ):
        cap = await _user_budget_cap("tenant-a", "auth0|alice")

    assert cap == pytest.approx(3.0)
    assert scoped_tenants == ["tenant-a"]


@pytest.mark.asyncio
async def test_user_budget_cap_surfaces_lookup_failure():
    from framework.llm.litellm_service import _user_budget_cap

    async def fake_get_user_monthly_cap(_user_id: str) -> float:
        raise RuntimeError("tenant db unavailable")

    with (
        patch("framework.database.connection.get_current_tenant", return_value="tenant-a"),
        patch(
            "framework.services.user_budget_service.get_user_monthly_cap",
            fake_get_user_monthly_cap,
        ),
        pytest.raises(RuntimeError, match="tenant db unavailable"),
    ):
        await _user_budget_cap("tenant-a", "auth0|alice")


# ---------------------------------------------------------------------------
# 10. Token counting fallback returns 0 when counter unavailable
# ---------------------------------------------------------------------------


def test_token_counter_fallback_returns_zero():
    """_litellm_token_counter returns 0 when litellm.token_counter is not available."""
    from framework.llm.litellm_service import _litellm_token_counter

    with patch("framework.llm.litellm_service._litellm_any") as mock_any:
        mock_any.token_counter = None  # simulate missing function
        result = _litellm_token_counter(model="openai/gpt-5.4", text="hello world")

    assert result == 0


# ---------------------------------------------------------------------------
# Streaming LLM slot leak / idle timeout (audit findings err#1, C3)
#
# Only the litellm + observability boundary is mocked; the real semaphore,
# _LLMSlotStream, _ManagedStream and _wrap_stream_with_metrics run.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streaming_slot_not_leaked_when_stream_never_iterated(service):
    """err#1: a stream that is opened but never iterated (the agent's
    ``asyncio.wait_for`` timing out, or anything between create_response
    returning and the first iteration raising) must not leak the slot. The
    slot is freed by ``aclose()`` — which the agent now always calls in a
    ``finally`` — and a double ``aclose()`` stays balanced."""

    async def _fake_stream():
        if False:
            yield SimpleNamespace(choices=[])

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=_fake_stream())
        stream = await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=True,
        )

        # Slot is held while the (un-iterated) stream is outstanding.
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(service._llm_semaphore.acquire(), timeout=0.01)

        # The agent's finally always closes the stream even though it was
        # never iterated; that must release the slot.
        await stream.aclose()
        await asyncio.wait_for(service._llm_semaphore.acquire(), timeout=0.05)
        service._llm_semaphore.release()

        # Closing again (full-drain path + finally) stays balanced — no
        # double-release inflating the semaphore past its bound.
        await stream.aclose()
        await _assert_semaphore_permits(service._llm_semaphore, 1)


@pytest.mark.asyncio
async def test_streaming_slot_released_when_provider_open_raises(service):
    """err#1/H12: a failure after acquiring the slot but before the stream is
    handed off (provider open error) must release the slot, not pin it."""

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(side_effect=RuntimeError("provider exploded"))
        with pytest.raises(RuntimeError, match="provider exploded"):
            await service.create_chat_completion(
                messages=[{"role": "user", "content": "hi"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
            )

    await _assert_semaphore_permits(service._llm_semaphore, 1)


@pytest.mark.asyncio
async def test_streaming_slot_released_when_open_cancelled(service):
    """err#1: a CancelledError while opening the stream (the agent's wait_for
    timing out cancels create_response) must release the slot — the guard
    catches CancelledError, not only Exception."""

    async def _cancelled_open(**_kwargs):
        raise asyncio.CancelledError()

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(side_effect=_cancelled_open)
        with pytest.raises(asyncio.CancelledError):
            await service.create_chat_completion(
                messages=[{"role": "user", "content": "hi"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
            )

    await _assert_semaphore_permits(service._llm_semaphore, 1)


@pytest.mark.asyncio
async def test_many_never_iterated_streams_do_not_exhaust_pool(service):
    """err#1 regression: the original bug exhausted the global pool after 30
    leaked slots, hanging every chat. With symmetric ownership, opening then
    closing many streams without iterating keeps the pool fully available."""

    service._llm_semaphore = asyncio.BoundedSemaphore(30)

    async def _fake_stream():
        if False:
            yield SimpleNamespace(choices=[])

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(side_effect=lambda **_k: _fake_stream())
        for _ in range(30):
            stream = await service.create_chat_completion(
                messages=[{"role": "user", "content": "hi"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
            )
            await stream.aclose()  # the agent's finally

    await _assert_semaphore_permits(service._llm_semaphore, 30)


@pytest.mark.asyncio
async def test_wrap_stream_with_metrics_raises_stream_idle_timeout(service):
    """C3: once the stream is open, a provider that stalls between chunks
    must raise StreamIdleTimeout instead of hanging for the whole budget."""
    from framework.llm.litellm_service import StreamIdleTimeout

    started = asyncio.Event()

    async def _stalling_stream():
        started.set()
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="hi"))])
        await asyncio.sleep(60)  # stall forever between chunks
        yield SimpleNamespace(choices=[])  # never reached

    with patch("framework.llm.litellm_service.LLM_STREAM_IDLE_TIMEOUT", 0.05):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=_stalling_stream(),
            messages=[],
            model="openai/gpt-5.4",
            context=None,
            stream=True,
        )
        with pytest.raises(StreamIdleTimeout) as exc_info:
            async for _ in wrapped:
                pass

    assert started.is_set()
    assert exc_info.value.model_name == "openai/gpt-5.4"
    assert exc_info.value.timeout_seconds == 0.05
    assert exc_info.value.stage == "inter_chunk"


@pytest.mark.asyncio
async def test_idle_stall_releases_slot_through_managed_stream(service):
    """C3 + err#1 together: a stall mid-stream raises StreamIdleTimeout and,
    because the agent always closes the managed stream in its finally, the
    slot is released rather than pinned forever."""
    from framework.llm.litellm_service import StreamIdleTimeout

    async def _stalling_stream():
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="hi"))])
        await asyncio.sleep(60)
        yield SimpleNamespace(choices=[])

    with (
        patch("framework.llm.litellm_service.LLM_STREAM_IDLE_TIMEOUT", 0.05),
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=_stalling_stream())
        stream = await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=True,
        )

        with pytest.raises(StreamIdleTimeout):
            async for _ in stream:
                pass

        # The agent's finally still runs aclose() after the error.
        await stream.aclose()

    await _assert_semaphore_permits(service._llm_semaphore, 1)


@pytest.mark.asyncio
async def test_pre_first_chunk_gap_longer_than_idle_timeout_does_not_abort(service):
    """ADV-2 P1: server-side reasoning before the first chunk (o-series high
    effort, large Anthropic thinking) emits nothing on the wire. The pre-first
    -chunk wait is bounded by the larger LLM_STREAM_FIRST_CHUNK_TIMEOUT, not
    the tight inter-chunk LLM_STREAM_IDLE_TIMEOUT, so a long-but-legitimate
    silent open must NOT raise StreamIdleTimeout."""
    from framework.llm.litellm_service import StreamIdleTimeout

    first_chunk_delay = 0.15  # longer than the idle bound, shorter than first-chunk bound

    async def _slow_to_open_stream():
        await asyncio.sleep(first_chunk_delay)  # silent server-side work, no chunk yet
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="hello"))])
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=" world"))])

    with (
        patch("framework.llm.litellm_service.LLM_STREAM_IDLE_TIMEOUT", 0.02),
        patch("framework.llm.litellm_service.LLM_STREAM_FIRST_CHUNK_TIMEOUT", 5.0),
    ):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=_slow_to_open_stream(),
            messages=[],
            model="openai/gpt-5.4",
            context=None,
            stream=True,
        )
        seen = []
        try:
            async for chunk in wrapped:
                seen.append(chunk.choices[0].delta.content)
        except StreamIdleTimeout as exc:  # pragma: no cover - assertion makes the failure explicit
            raise AssertionError(
                f"pre-first-chunk gap ({first_chunk_delay}s) wrongly aborted under the inter-chunk idle bound: {exc}"
            ) from exc

    assert seen == ["hello", " world"]


@pytest.mark.asyncio
async def test_inter_chunk_stall_still_raises_idle_timeout_and_releases_slot(service):
    """ADV-2 P1 (other half): the first-chunk exemption must not weaken the
    inter-chunk guard. With the first-chunk budget generous, a stall *after*
    the first chunk still raises StreamIdleTimeout bound by the tight
    LLM_STREAM_IDLE_TIMEOUT, and the slot is released via the managed stream."""
    from framework.llm.litellm_service import StreamIdleTimeout

    async def _stall_after_first_chunk():
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="hi"))])
        await asyncio.sleep(60)  # stall between chunks, well past the idle bound
        yield SimpleNamespace(choices=[])  # never reached

    with (
        patch("framework.llm.litellm_service.LLM_STREAM_IDLE_TIMEOUT", 0.05),
        patch("framework.llm.litellm_service.LLM_STREAM_FIRST_CHUNK_TIMEOUT", 30.0),
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
    ):
        mock_litellm.acompletion = AsyncMock(return_value=_stall_after_first_chunk())
        stream = await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=True,
        )

        with pytest.raises(StreamIdleTimeout) as exc_info:
            async for _ in stream:
                pass

        # The agent's finally still runs aclose() after the error.
        await stream.aclose()

    # The tight inter-chunk bound fired, not the generous first-chunk one.
    assert exc_info.value.timeout_seconds == 0.05
    assert exc_info.value.stage == "inter_chunk"
    await _assert_semaphore_permits(service._llm_semaphore, 1)


# ---------------------------------------------------------------------------
# Responses-event heartbeat: on the Responses path the idle timeout bounds raw
# Responses events, not adapted chunks. The adapter consumes function-call
# argument deltas and reasoning events without yielding, and that silence is
# not a stream stall.
# ---------------------------------------------------------------------------


def _counter_calls(emit_mock, counter_name):
    return [call for call in emit_mock.call_args_list if counter_name in (call.kwargs.get("counters") or {})]


@pytest.mark.asyncio
async def test_adapter_silent_tool_call_stream_is_rescued_by_responses_event_heartbeat(service):
    """A model streaming a large tool call emits only function-call argument
    deltas, which the adapter accumulates without yielding until stream end.
    Raw Responses events are flowing the whole time, so the idle bound must keep
    waiting — and emit the rescue counter — instead of killing the healthy
    stream."""
    from framework.llm.litellm_service import _ResponsesEventHeartbeat

    async def _raw_events():
        yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Running the query.")
        yield SimpleNamespace(
            type="response.output_item.added",
            output_index=1,
            item=SimpleNamespace(
                type="function_call",
                call_id="call_1",
                id="fc_1",
                name="run_query",
                arguments="",
                model_dump=lambda: {
                    "type": "function_call",
                    "call_id": "call_1",
                    "id": "fc_1",
                    "name": "run_query",
                    "arguments": "",
                },
            ),
        )
        # Raw argument deltas keep arriving well past the adapted-chunk idle
        # budget while the adapter yields nothing.
        for _ in range(40):
            await asyncio.sleep(0.01)
            yield SimpleNamespace(
                type="response.function_call_arguments.delta",
                output_index=1,
                item_id="fc_1",
                delta='{"',
            )
        yield SimpleNamespace(type="response.completed", response=SimpleNamespace(id="resp_tool", output=[]))

    responses_event_heartbeat = _ResponsesEventHeartbeat()
    meta: dict = {}
    adapted = service._adapt_responses_stream(
        _raw_events(),
        meta,
        model="openai/gpt-5.4",
        responses_event_heartbeat=responses_event_heartbeat,
    )

    with (
        patch("framework.llm.litellm_service.LLM_STREAM_IDLE_TIMEOUT", 0.1),
        patch("framework.llm.litellm_service._emit_llm_histograms_async") as emit_mock,
    ):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=adapted,
            messages=[],
            model="openai/gpt-5.4",
            context=None,
            stream=True,
            response_metadata=meta,
            responses_event_heartbeat=responses_event_heartbeat,
        )
        chunks = [chunk async for chunk in wrapped]

    tool_chunks = [c for c in chunks if getattr(c.choices[0].delta, "tool_calls", None)]
    assert len(tool_chunks) == 1
    tool_call = tool_chunks[0].choices[0].delta.tool_calls[0]
    assert tool_call.function.name == "run_query"
    assert tool_call.function.arguments == '{"' * 40

    assert len(_counter_calls(emit_mock, "llm.stream.adapter_silent_rescue")) == 1
    assert not _counter_calls(emit_mock, "llm.stream.idle_timeout")


@pytest.mark.asyncio
async def test_reasoning_only_raw_events_rescue_first_chunk_budget(service):
    """A reasoning episode without summary text produces raw events the
    adapter consumes without yielding (here: ignored lifecycle events). Even
    past the first-chunk budget, those raw events prove the provider is alive
    and the wait must continue."""
    from framework.llm.litellm_service import _ResponsesEventHeartbeat

    async def _raw_events():
        for _ in range(40):
            await asyncio.sleep(0.01)
            yield SimpleNamespace(type="response.in_progress")
        yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Answer.")
        yield SimpleNamespace(type="response.completed", response=SimpleNamespace(id="resp_reason", output=[]))

    responses_event_heartbeat = _ResponsesEventHeartbeat()
    meta: dict = {}
    adapted = service._adapt_responses_stream(
        _raw_events(),
        meta,
        model="openai/gpt-5.4",
        responses_event_heartbeat=responses_event_heartbeat,
    )

    with (
        patch("framework.llm.litellm_service.LLM_STREAM_IDLE_TIMEOUT", 0.1),
        patch("framework.llm.litellm_service.LLM_STREAM_FIRST_CHUNK_TIMEOUT", 0.1),
        patch("framework.llm.litellm_service._emit_llm_histograms_async") as emit_mock,
    ):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=adapted,
            messages=[],
            model="openai/gpt-5.4",
            context=None,
            stream=True,
            response_metadata=meta,
            responses_event_heartbeat=responses_event_heartbeat,
        )
        contents = [
            chunk.choices[0].delta.content
            async for chunk in wrapped
            if getattr(chunk.choices[0].delta, "content", None)
        ]

    assert contents == ["Answer."]
    assert len(_counter_calls(emit_mock, "llm.stream.adapter_silent_rescue")) == 1
    assert not _counter_calls(emit_mock, "llm.stream.idle_timeout")


@pytest.mark.asyncio
async def test_true_raw_silence_mid_stream_still_raises_idle_timeout(service):
    """When raw Responses events themselves stop, the event heartbeat must not
    weaken the guard: the stall raises StreamIdleTimeout on the tight
    inter-chunk budget and emits the true-stall counter."""
    from framework.llm.litellm_service import StreamIdleTimeout, _ResponsesEventHeartbeat

    async def _raw_events():
        yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="hi")
        await asyncio.sleep(60)  # the provider connection goes quiet
        yield SimpleNamespace(type="response.completed", response=SimpleNamespace(id="resp_stall", output=[]))

    responses_event_heartbeat = _ResponsesEventHeartbeat()
    meta: dict = {}
    adapted = service._adapt_responses_stream(
        _raw_events(),
        meta,
        model="openai/gpt-5.4",
        responses_event_heartbeat=responses_event_heartbeat,
    )

    with (
        patch("framework.llm.litellm_service.LLM_STREAM_IDLE_TIMEOUT", 0.05),
        patch("framework.llm.litellm_service._emit_llm_histograms_async") as emit_mock,
    ):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=adapted,
            messages=[],
            model="openai/gpt-5.4",
            context=None,
            stream=True,
            response_metadata=meta,
            responses_event_heartbeat=responses_event_heartbeat,
        )
        with pytest.raises(StreamIdleTimeout) as exc_info:
            async for _ in wrapped:
                pass

    assert exc_info.value.stage == "inter_chunk"
    assert exc_info.value.timeout_seconds == 0.05
    assert len(_counter_calls(emit_mock, "llm.stream.idle_timeout")) == 1
    assert not _counter_calls(emit_mock, "llm.stream.adapter_silent_rescue")


@pytest.mark.asyncio
async def test_true_raw_silence_before_first_event_uses_first_chunk_budget(service):
    """With zero raw Responses events ever arriving, the event heartbeat changes nothing:
    the pre-first-chunk wait is still bounded by the generous first-chunk
    budget and raises with the first_chunk stage."""
    from framework.llm.litellm_service import StreamIdleTimeout, _ResponsesEventHeartbeat

    async def _raw_events():
        await asyncio.sleep(60)  # never emits a single event
        yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="late")

    responses_event_heartbeat = _ResponsesEventHeartbeat()
    meta: dict = {}
    adapted = service._adapt_responses_stream(
        _raw_events(),
        meta,
        model="openai/gpt-5.4",
        responses_event_heartbeat=responses_event_heartbeat,
    )

    with (
        patch("framework.llm.litellm_service.LLM_STREAM_IDLE_TIMEOUT", 0.02),
        patch("framework.llm.litellm_service.LLM_STREAM_FIRST_CHUNK_TIMEOUT", 0.08),
        patch("framework.llm.litellm_service._emit_llm_histograms_async") as emit_mock,
    ):
        wrapped = service._wrap_stream_with_metrics(
            stream_generator=adapted,
            messages=[],
            model="openai/gpt-5.4",
            context=None,
            stream=True,
            response_metadata=meta,
            responses_event_heartbeat=responses_event_heartbeat,
        )
        with pytest.raises(StreamIdleTimeout) as exc_info:
            async for _ in wrapped:
                pass

    assert exc_info.value.stage == "first_chunk"
    assert exc_info.value.timeout_seconds == 0.08
    assert len(_counter_calls(emit_mock, "llm.stream.idle_timeout")) == 1
    assert not _counter_calls(emit_mock, "llm.stream.adapter_silent_rescue")


# ---------------------------------------------------------------------------
# Option B retry reconciliation (#75): the interactive streaming-open path has
# exactly ONE retry owner — the jittered RetryManager layer — with litellm's
# internal retries disabled (num_retries=0). These tests mock only the
# litellm + observability boundary; the real semaphore, _llm_stream_slot,
# _open_stream_with_retry, _interactive_open_retry_config, RetryManager and
# tenacity all run.
# ---------------------------------------------------------------------------


_OPTB_PATCHES = (
    "framework.llm.litellm_service.normalize_llm_parameters",
    "framework.llm.litellm_service.start_llm_span",
    "framework.llm.litellm_service.finish_llm_span",
    "framework.llm.litellm_service.annotate_llmobs_span",
    "framework.llm.litellm_service.annotation_context",
    "framework.llm.litellm_service.build_prompt_metadata",
    "framework.llm.litellm_service.build_input_data",
    "framework.observability.tracing.start_span",
    "framework.observability.metrics.MetricsClient.get",
)


@contextlib.contextmanager
def _optb_boundary(acompletion_side_effect):
    """Mock only the litellm + observability boundary; everything inside
    create_chat_completion (slot, retry, RetryManager, tenacity) runs for
    real. Returns the litellm mock so the test can assert call kwargs."""
    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch(_OPTB_PATCHES[0], side_effect=lambda _m, **p: p),
        patch(_OPTB_PATCHES[1], return_value=MagicMock()),
        patch(_OPTB_PATCHES[2]),
        patch(_OPTB_PATCHES[3]),
        patch(_OPTB_PATCHES[4]),
        patch(_OPTB_PATCHES[5], return_value={}),
        patch(_OPTB_PATCHES[6], return_value=[]),
        patch(_OPTB_PATCHES[7]),
        patch(_OPTB_PATCHES[8]),
    ):
        # Real litellm exception types (the mock replaces the module, but the
        # retry set is captured at import time from the real classes).
        import litellm as _real_litellm

        mock_litellm.exceptions = _real_litellm.exceptions
        mock_litellm.acompletion = AsyncMock(side_effect=acompletion_side_effect)
        yield mock_litellm


def _rate_limit_error() -> Exception:
    import litellm

    return litellm.exceptions.RateLimitError("rate limited", model="openai/gpt-5.4", llm_provider="openai")


def _context_window_error() -> Exception:
    import litellm

    return litellm.exceptions.ContextWindowExceededError(
        "prompt too large", model="openai/gpt-5.4", llm_provider="openai"
    )


def _auth_error() -> Exception:
    import litellm

    return litellm.exceptions.AuthenticationError("bad api key", model="openai/gpt-5.4", llm_provider="openai")


async def _empty_stream():
    if False:
        yield SimpleNamespace(choices=[])


@pytest.mark.asyncio
async def test_interactive_config_is_jittered_not_zero_delay_constant():
    """Proof (1) backbone: the single interactive retry layer uses tenacity
    ``wait_random_exponential`` (jitter), NOT the zero-delay constant retry
    litellm would otherwise apply to generic APIErrors. Two evaluations at
    the same attempt differ, and no wait is the degenerate 0.0."""
    from tenacity import wait_random_exponential

    from framework.llm.litellm_service import LiteLLMService

    cfg = LiteLLMService._interactive_open_retry_config()

    assert isinstance(cfg["wait"], wait_random_exponential)
    wait_fn = cfg["wait"]
    samples = {wait_fn(SimpleNamespace(attempt_number=2, outcome=None)) for _ in range(25)}
    assert len(samples) > 1, "wait is constant — jitter not applied"
    assert all(s > 0 for s in samples), "a 0.0 wait means zero-delay constant retry leaked in"
    # The whole sequence is wall-clock bounded so jitter can't blow the budget.
    assert cfg["max_total_retry_time"] is not None


@pytest.mark.asyncio
async def test_transient_rate_limit_retried_by_jittered_layer_and_litellm_retries_disabled(service):
    """Proofs (1)+(2): a transient RateLimitError on the interactive open is
    retried by the jittered RetryManager layer (provider called more than
    once, then succeeds), AND every provider call passes ``num_retries=0`` so
    litellm's internal retry is a no-op — no double-retry stacking. The total
    provider call count equals the single layer's attempt count, not the
    product of two retry layers."""

    calls = {"n": 0}

    async def _side_effect(**_kwargs):
        calls["n"] += 1
        if calls["n"] < 3:
            raise _rate_limit_error()
        return _empty_stream()

    with (
        patch("framework.llm.litellm_service.LLM_STREAM_RETRY_BASE_DELAY", 0.001),
        patch("framework.llm.litellm_service.LLM_STREAM_RETRY_MAX_DELAY", 0.01),
        patch("framework.llm.litellm_service.LLM_STREAM_IDLE_TIMEOUT", 0.25),
        _optb_boundary(_side_effect) as mock_litellm,
    ):
        response_metadata: dict[str, object] = {}
        stream = await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=True,
            response_metadata=response_metadata,
        )
        await stream.aclose()

    # Retried by the single layer: 2 transient failures + 1 success == 3.
    assert calls["n"] == 3
    assert mock_litellm.acompletion.await_count == 3

    # Proof (2): EVERY provider call disabled litellm's internal retry. If
    # litellm retried internally too, the same RateLimitError would be retried
    # by both layers (the classic 3x4 stack); num_retries=0 forecloses that.
    for call in mock_litellm.acompletion.await_args_list:
        assert call.kwargs["num_retries"] == 0
        assert "stream_timeout" not in call.kwargs

    prepare_diagnostics = response_metadata["_trace_diagnostics"]["prepare_model_stream"]
    assert prepare_diagnostics["fields"]["retry_attempt_count"] == 3
    assert prepare_diagnostics["fields"]["retry_backoff_ms"] >= 0
    prepare_span_names = [span["name"] for span in prepare_diagnostics["spans"]]
    assert prepare_span_names.count("llm_semaphore_wait") == 3
    # The provider call is its own section so the agent can replay it as a
    # sibling phase instead of a child of preparation.
    assert prepare_span_names.count("open_provider_stream") == 0
    provider_diagnostics = response_metadata["_trace_diagnostics"]["open_provider_stream"]
    assert [span["name"] for span in provider_diagnostics["spans"]] == ["open_provider_stream"] * 3

    # Slot fully released after success path completes.
    await _assert_semaphore_permits(service._llm_semaphore, 1)


@pytest.mark.asyncio
async def test_create_chat_completion_stream_records_response_diagnostics(service):
    async def _stream():
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="hi", reasoning_content=None, tool_calls=None))],
            model="openai/gpt-5.4",
        )
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content=None), finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=0, completion_tokens=0),
            model="openai/gpt-5.4",
        )

    async def _side_effect(**_kwargs):
        return _stream()

    with (
        _optb_boundary(_side_effect) as mock_litellm,
        patch("framework.llm.litellm_service._record_llm_usage_event", new_callable=AsyncMock),
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
    ):
        response_metadata: dict[str, object] = {}
        stream = await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=True,
            response_metadata=response_metadata,
        )
        chunks = [chunk async for chunk in stream]

    assert len(chunks) == 2
    assert mock_litellm.acompletion.await_count == 1

    diagnostics = response_metadata["_trace_diagnostics"]
    assert "prepare_model_stream" in diagnostics
    stream_fields = diagnostics["stream_model_response"]["fields"]
    assert stream_fields["operation"] == "chat_completion"
    assert stream_fields["effective_model"] == "openai/gpt-5.4"
    assert stream_fields["provider_chunk_count"] == 2
    assert stream_fields["emitted_chunk_count"] == 2
    assert stream_fields["stream_consumption_ms"] >= 0

    await _assert_semaphore_permits(service._llm_semaphore, 1)


@pytest.mark.asyncio
async def test_slot_released_before_backoff_sleep(service):
    """Proof (3): the slot is NOT held across the jittered backoff sleep.

    The retry wraps the open *around* ``_llm_stream_slot``, so on a transient
    failure the slot's ``finally`` releases it before tenacity sleeps. With a
    pool of exactly 1, the first attempt acquires the only slot then fails
    transiently. While the retry layer is sleeping in its (generous) backoff
    before attempt 2, a concurrent task tries to grab the slot. It can only
    succeed if the failed attempt already released it — i.e. the slot is not
    pinned across the sleep. The slot-handoff also lets us pinpoint the
    backoff window: the provider side-effect is called once (attempt 1, which
    raises); the gap before the second call *is* the backoff."""

    service._llm_semaphore = asyncio.BoundedSemaphore(1)
    first_attempt_failed = asyncio.Event()
    acquired_during_backoff = asyncio.Event()

    async def _side_effect(**_kwargs):
        if first_attempt_failed.is_set():
            # Attempt 2: only reached after the backoff sleep elapsed.
            return _empty_stream()
        first_attempt_failed.set()
        raise _rate_limit_error()

    async def _probe_slot_during_backoff():
        # Once attempt 1 has raised, the layer is about to (or already did)
        # release the slot and enter the jittered backoff sleep. The slot
        # must be acquirable within that generous window.
        await first_attempt_failed.wait()
        await asyncio.wait_for(service._llm_semaphore.acquire(), timeout=1.0)
        acquired_during_backoff.set()
        service._llm_semaphore.release()

    # Backoff window (~0.4s) >> the probe's acquire, so the probe lands
    # squarely inside the sleep rather than racing attempt 2.
    with (
        patch("framework.llm.litellm_service.LLM_STREAM_RETRY_BASE_DELAY", 0.4),
        patch("framework.llm.litellm_service.LLM_STREAM_RETRY_MAX_DELAY", 0.4),
        _optb_boundary(_side_effect),
    ):
        probe = asyncio.create_task(_probe_slot_during_backoff())
        stream = await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=True,
        )
        await probe
        await stream.aclose()

    assert first_attempt_failed.is_set(), "first attempt never ran"
    assert acquired_during_backoff.is_set(), (
        "slot was held across the jittered backoff sleep — Option B contract violated"
    )
    await _assert_semaphore_permits(service._llm_semaphore, 1)


@pytest.mark.asyncio
async def test_total_retry_time_bounded_by_turn_budget(service):
    """Proof (4): with the provider failing transiently forever, the WHOLE
    retry sequence (all opens + jittered backoffs) is bounded by
    ``stop_after_delay`` and finishes far inside the agent's 300s turn
    budget — jittered retries can never blow the budget."""
    import time

    async def _always_rate_limited(**_kwargs):
        raise _rate_limit_error()

    total_cap = 1.5  # stand-in for the production LLM_STREAM_RETRY_MAX_TOTAL
    with (
        patch("framework.llm.litellm_service.LLM_STREAM_RETRY_MAX_TOTAL", total_cap),
        patch("framework.llm.litellm_service.LLM_STREAM_RETRY_MAX_ATTEMPTS", 50),
        patch("framework.llm.litellm_service.LLM_STREAM_RETRY_BASE_DELAY", 0.2),
        patch("framework.llm.litellm_service.LLM_STREAM_RETRY_MAX_DELAY", 0.5),
        _optb_boundary(_always_rate_limited),
    ):
        t0 = time.perf_counter()
        with pytest.raises(Exception) as exc_info:  # noqa: PT011 - type asserted below
            await service.create_chat_completion(
                messages=[{"role": "user", "content": "hi"}],
                model="openai/gpt-5.4",
                temperature=0.7,
                stream=True,
            )
        elapsed = time.perf_counter() - t0

    # stop_after_delay ended it; well under the 300s DEFAULT_LLM_TIMEOUT even
    # with the attempt cap raised to 50 (so it's the *time* bound that fired).
    assert elapsed < total_cap + 2.0, f"retry sequence ran {elapsed:.2f}s, total cap {total_cap}s not enforced"
    assert elapsed < 300, "retry envelope must stay inside the agent turn budget"
    # The original typed transient propagates (reraise=True), not RetryError.
    import litellm

    assert isinstance(exc_info.value, litellm.exceptions.RateLimitError)
    await _assert_semaphore_permits(service._llm_semaphore, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("make_error", "exc_name"),
    [
        (_context_window_error, "ContextWindowExceededError"),
        (_auth_error, "AuthenticationError"),
    ],
)
async def test_non_transient_errors_not_retried_and_typed(service, make_error, exc_name):
    """Proof (5): non-transient errors (ContextWindowExceeded / Auth — both
    APIError subclasses, deliberately excluded from the retry set) are NOT
    retried. The provider is called exactly once and the original typed
    exception propagates so the #42 public-contract / agent recovery paths
    keep working."""

    calls = {"n": 0}

    async def _side_effect(**_kwargs):
        calls["n"] += 1
        raise make_error()

    with (
        _optb_boundary(_side_effect) as mock_litellm,
        pytest.raises(Exception) as exc_info,  # noqa: PT011 - type asserted below
    ):
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=True,
        )

    assert calls["n"] == 1, f"{exc_name} was retried — non-transient must propagate immediately"
    assert mock_litellm.acompletion.await_count == 1
    assert type(exc_info.value).__name__ == exc_name
    await _assert_semaphore_permits(service._llm_semaphore, 1)


@pytest.mark.asyncio
async def test_chat_snapshot_provider_request_records_the_wire_payload(service):
    """The recorded provider request is the only record of the sent bytes.

    The snapshot blobs hold the arrays ``create_chat_completion`` was handed;
    ``litellm_params`` is what goes on the wire, after role normalization and
    Anthropic cache tagging. Dropping ``messages``/``tools`` from the record as
    "already blob-backed" silently discarded the transformed form, so the
    provider request must carry them whole.
    """

    async def _stream():
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content=None), finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=0, completion_tokens=0),
            model="openai/gpt-5.4",
        )

    async def _side_effect(**_kwargs):
        return _stream()

    tools = [
        {
            "type": "function",
            "function": {"name": "lookup", "description": "x" * 512, "parameters": {"type": "object"}},
        }
    ]
    messages = [
        {"role": "system", "content": "Be helpful"},
        {"role": "user", "content": "y" * 4096},
    ]

    with (
        _optb_boundary(_side_effect) as mock_litellm,
        patch("framework.llm.litellm_service._record_llm_usage_event", new_callable=AsyncMock),
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
        patch("framework.llm.litellm_service.record_llm_request_snapshot", new=AsyncMock()) as snapshot,
    ):
        stream = await service.create_chat_completion(
            messages=messages,
            model="openai/gpt-5.4",
            temperature=0.7,
            tools=tools,
            stream=True,
            response_metadata={},
        )
        async for _ in stream:
            pass

    assert mock_litellm.acompletion.await_count == 1
    sent = mock_litellm.acompletion.await_args.kwargs

    provider_request = snapshot.await_args.kwargs["params"]["provider_request"]
    assert provider_request["messages"] == sent["messages"]
    assert provider_request["tools"] == sent["tools"]
    assert provider_request["model"] == "openai/gpt-5.4"
    assert provider_request["stream"] is True
    assert provider_request["tool_choice"] == "auto"
    # The exact prompt is still captured, through the blob arguments.
    assert snapshot.await_args.kwargs["messages"] == messages
    assert snapshot.await_args.kwargs["tools"] == tools
