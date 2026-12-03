"""Unit tests for OpenAI/xAI Responses API and prompt-cache parameter tuning.

Covers:

- ``service_tier`` and ``store`` plumbing through ``create_response``
- Responses API ``text.format`` and ``text.verbosity`` plumbing
- ``service_tier`` plumbing through ``create_chat_completion``
- Cache routing/retention reaches both dispatch APIs; unsupported models omit retention
- OpenRouter cache routing reaches the pinned LiteLLM adapter
- xAI prompt-cache routing through chat-completions and Responses adapters
- ``AGENTFLOW_CHAT_SERVICE_TIER`` / ``AGENTFLOW_BACKGROUND_SERVICE_TIER``
  env-var resolution with validation + warn-once fallback
"""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from framework.context.tool_context import clear_context, set_agent_name, set_conversation_id
from framework.llm import service_tier as service_tier_module
from framework.llm._prompt_cache import (
    _openai_prompt_cache_key,
    _openai_prompt_cache_retention,
    _openrouter_prompt_cache_key,
    _xai_prompt_cache_key,
)
from framework.llm.capacity import ProviderCapacity
from framework.llm.litellm_service import LiteLLMService
from framework.llm.reasoning import ReasoningConfig
from framework.llm.response_formats import strict_json_schema
from framework.llm.service_tier import (
    get_background_service_tier,
    get_chat_service_tier,
    service_tier_for_model,
)
from framework.models.executable import ExecutionContext
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials
from tests.fixtures.process_settings import configure_process_settings, reset_process_settings


@pytest.fixture(autouse=True)
def _reset_warn_once():
    service_tier_module._LOGGED_UNSUPPORTED_SERVICE_TIER_PROVIDERS.clear()
    yield
    service_tier_module._LOGGED_UNSUPPORTED_SERVICE_TIER_PROVIDERS.clear()


@pytest.fixture()
def _clear_tier_env(monkeypatch):
    reset_process_settings(monkeypatch, "AGENTFLOW_CHAT_SERVICE_TIER")
    reset_process_settings(monkeypatch, "AGENTFLOW_BACKGROUND_SERVICE_TIER")
    yield


# ---------------------------------------------------------------------------
# Process service tiers reject malformed policy before any provider dispatch.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["AGENTFLOW_CHAT_SERVICE_TIER", "AGENTFLOW_BACKGROUND_SERVICE_TIER"])
@pytest.mark.parametrize("value", ["AUTO", "Priority", " flex ", "turbo"])
def test_process_service_tier_rejects_non_canonical_configuration(monkeypatch, name, value):
    with pytest.raises(ValueError, match=name):
        configure_process_settings(monkeypatch, **{name: value})


def test_get_chat_service_tier_reads_chat_env(monkeypatch):
    configure_process_settings(monkeypatch, AGENTFLOW_CHAT_SERVICE_TIER="priority")
    assert get_chat_service_tier() == "priority"


def test_get_background_service_tier_reads_background_env(monkeypatch):
    configure_process_settings(monkeypatch, AGENTFLOW_BACKGROUND_SERVICE_TIER="flex")
    assert get_background_service_tier() == "flex"


def test_get_service_tier_returns_none_when_unset(_clear_tier_env):
    assert get_chat_service_tier() is None
    assert get_background_service_tier() is None


def test_service_tier_for_model_uses_provider_capability():
    assert service_tier_for_model("priority", "openai/gpt-5.4") == "priority"
    assert service_tier_for_model("priority", "gemini/gemini-3.1-pro-preview") == "priority"
    assert service_tier_for_model("flex", "gemini/gemini-3.5-flash-lite") == "flex"
    assert service_tier_for_model("priority", "xai/grok-4") == "priority"
    assert service_tier_for_model("flex", "xai/grok-4") is None
    assert service_tier_for_model("priority", "anthropic/claude-sonnet-4-6") is None


def test_openai_prompt_cache_key_is_bounded_and_hashed():
    key = _openai_prompt_cache_key(
        model="openai/gpt-5.4",
        tenant_id="tenant-with-a-long-identifier",
        agent_name="Main Agent",
    )

    assert key is not None
    assert len(key) <= 64
    assert key.startswith("af:")
    assert "tenant-with-a-long-identifier" not in key
    assert key.endswith(":main-agent")
    with pytest.raises(ValueError, match="no provider prefix"):
        _openai_prompt_cache_key(
            model="gpt-5.4",
            tenant_id="tenant-with-a-long-identifier",
            agent_name="Main Agent",
        )


def test_openai_prompt_cache_key_omits_non_openai_models():
    assert (
        _openai_prompt_cache_key(
            model="anthropic/claude-sonnet-4-6",
            tenant_id="tenant-a",
            agent_name="MainAgent",
        )
        is None
    )


def test_openrouter_session_routing_key_is_tenant_and_conversation_scoped():
    key = _openrouter_prompt_cache_key(
        model="openrouter/openai/gpt-5.4",
        tenant_id="tenant-a",
        agent_name="MainAgent",
        conversation_id="conv-1",
    )

    assert key is not None
    assert key.startswith("af-or:")
    assert len(key) <= 256
    assert "conv-1" not in key
    assert key == _openrouter_prompt_cache_key(
        model="openrouter/openai/gpt-5.4",
        tenant_id="tenant-a",
        agent_name="MainAgent",
        conversation_id="conv-1",
    )
    assert key != _openrouter_prompt_cache_key(
        model="openrouter/openai/gpt-5.4",
        tenant_id="tenant-b",
        agent_name="MainAgent",
        conversation_id="conv-1",
    )
    assert key != _openrouter_prompt_cache_key(
        model="openrouter/openai/gpt-5.4",
        tenant_id="tenant-a",
        agent_name="MainAgent",
        conversation_id="conv-2",
    )
    assert key != _openrouter_prompt_cache_key(
        model="openrouter/openai/gpt-5.4",
        tenant_id=None,
        agent_name="MainAgent",
        conversation_id="conv-1",
    )
    assert _openrouter_prompt_cache_key(
        model="openrouter/openai/gpt-5.4",
        tenant_id="tenant-a",
        agent_name="MainAgent",
        conversation_id=" ",
    ) == _openrouter_prompt_cache_key(
        model="openrouter/openai/gpt-5.4",
        tenant_id="tenant-a",
        agent_name="MainAgent",
        conversation_id=None,
    )


def test_xai_prompt_cache_key_is_bounded_hashed_and_scoped_to_tenant_conversation():
    key = _xai_prompt_cache_key(
        model="xai/grok-4",
        tenant_id="tenant-with-a-long-identifier",
        conversation_id="conversation-with-a-long-identifier",
    )

    assert key is not None
    assert len(key) <= 64
    assert key.startswith("af:xai:")
    assert "tenant-with-a-long-identifier" not in key
    assert "conversation-with-a-long-identifier" not in key
    assert _xai_prompt_cache_key(model="xai/grok-4", tenant_id="tenant-a", conversation_id="conversation-a") != (
        _xai_prompt_cache_key(model="xai/grok-4", tenant_id="tenant-b", conversation_id="conversation-a")
    )
    assert _xai_prompt_cache_key(model="xai/grok-4", tenant_id="tenant-a", conversation_id="conversation-a") != (
        _xai_prompt_cache_key(model="xai/grok-4", tenant_id="tenant-a", conversation_id="conversation-b")
    )


@pytest.mark.parametrize(
    ("model", "tenant_id", "conversation_id"),
    [
        ("openai/gpt-5.4", "tenant-a", "conversation-a"),
        ("xai/grok-4", None, "conversation-a"),
        ("xai/grok-4", "tenant-a", None),
        ("xai/grok-4", "", "conversation-a"),
        ("xai/grok-4", "tenant-a", ""),
        ("xai/grok-4", "tenant-a", "   "),
    ],
)
def test_xai_prompt_cache_key_omits_non_xai_or_incomplete_scope(model, tenant_id, conversation_id):
    assert _xai_prompt_cache_key(model=model, tenant_id=tenant_id, conversation_id=conversation_id) is None


@pytest.mark.parametrize(
    ("tenant_id", "conversation_id", "message"),
    [
        (object(), "conversation-a", "xAI tenant_id must be a string when provided"),
        ("tenant-a", object(), "xAI conversation_id must be a string when provided"),
    ],
)
def test_xai_prompt_cache_key_rejects_malformed_scope(tenant_id, conversation_id, message):
    with pytest.raises(ValueError, match=message):
        _xai_prompt_cache_key(
            model="xai/grok-4",
            tenant_id=tenant_id,
            conversation_id=conversation_id,
        )


# ---------------------------------------------------------------------------
# create_response — service_tier + store plumbing
# ---------------------------------------------------------------------------


def _make_service() -> LiteLLMService:
    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-5.4"
    svc.request_timeout = 60
    svc._tenant_llm_service = None
    svc._provider_capacity = ProviderCapacity(1)
    return svc


@contextlib.contextmanager
def _patched_response_call(captured_params: dict) -> Iterator[None]:
    async def _fake_aresponses(**kwargs):
        captured_params.update(kwargs)

        async def _empty_stream():
            if False:  # pragma: no cover - keeps the fixture an async iterator.
                yield None

        return _empty_stream()

    with (
        patch("framework.llm.providers.litellm_transport.litellm") as mock_litellm_any,
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=ResolvedLiteLLMCredentials()),
        ),
        patch(
            "framework.llm.litellm_service.admit_llm_request",
            new=AsyncMock(return_value=SimpleNamespace(has_reservations=False)),
        ),
    ):
        mock_litellm_any.aresponses = AsyncMock(side_effect=_fake_aresponses)
        yield


@contextlib.contextmanager
def _patched_chat_completion(
    captured_kwargs: dict,
    *,
    credential_params: dict | None = None,
) -> Iterator[None]:
    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, cost_in_usd_ticks=1),
    )

    async def _fake_acompletion(**kwargs):
        captured_kwargs.update(kwargs)
        if kwargs.get("stream"):

            async def _stream():
                yield SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content="ok", tool_calls=None),
                            finish_reason="stop",
                        )
                    ]
                )

            return _stream()
        return fake_response

    from framework.llm.providers.chat import chat_adapter_for_model
    from framework.llm.providers.litellm_transport import LiteLLMChatAdapter

    with (
        patch(
            "framework.llm.litellm_service.chat_adapter_for_model",
            side_effect=lambda model: (
                LiteLLMChatAdapter() if model.startswith("xai/") else chat_adapter_for_model(model)
            ),
        ),
        patch("framework.billing.usage_recording.record_llm_usage_event", new=AsyncMock()),
        patch("framework.llm.providers.litellm_transport.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(return_value=ResolvedLiteLLMCredentials(params=credential_params or {})),
        ),
        patch(
            "framework.llm.litellm_service.admit_llm_request",
            new=AsyncMock(return_value=SimpleNamespace(has_reservations=False)),
        ),
    ):
        mock_litellm.acompletion = AsyncMock(side_effect=_fake_acompletion)
        yield


@contextlib.contextmanager
def _patched_service_dependencies(handler, *, model: str):
    with (
        patch("framework.llm.providers.chat.get_shared_http_client", return_value=handler.client),
        patch(
            "framework.llm.providers.litellm_transport.shared_request_client",
            return_value=handler,
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model=model, policy=SimpleNamespace(mode="platform"))),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(
                return_value=ResolvedLiteLLMCredentials(
                    params={
                        "api_key": "synthetic-xai-key",
                        "base_url": "https://api.x.ai/v1",
                        "extra_headers": {"x-existing-header": "keep-me"},
                    }
                )
            ),
        ),
        patch(
            "framework.llm.litellm_service.admit_llm_request",
            new=AsyncMock(return_value=SimpleNamespace(has_reservations=False)),
        ),
        patch("framework.llm.litellm_service.record_llm_request_snapshot", new=AsyncMock()),
        patch("framework.billing.usage_recording.record_llm_usage_event", new=AsyncMock()) as usage_recorder,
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
        yield usage_recorder


async def test_create_response_forwards_service_tier_and_never_stores():
    svc = _make_service()

    captured_params: dict = {}
    context = ExecutionContext(call_id="c1", conversation_id="conv-1")

    with _patched_response_call(captured_params):
        await svc.create_response(
            messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=1.0,
            stream=True,
            context=context,
            service_tier="flex",
        )

    assert captured_params.get("service_tier") == "flex"
    assert captured_params["store"] is False


@pytest.mark.parametrize(
    ("model", "retention", "expected"),
    [
        ("openai/gpt-5.4", None, "24h"),
        ("openai/gpt-5.4-2026-03-05", "in_memory", "in_memory"),
        ("openai/gpt-5.5", None, "24h"),
        ("openai/gpt-5.4-mini", None, None),
    ],
)
async def test_create_response_forwards_openai_prompt_cache_key(monkeypatch, model, retention, expected):
    reset_process_settings(monkeypatch, "OPENAI_PROMPT_CACHE_RETENTION")
    if retention is not None:
        configure_process_settings(monkeypatch, OPENAI_PROMPT_CACHE_RETENTION=retention)
    svc = _make_service()

    captured_params: dict = {}
    context = ExecutionContext(call_id="c1", conversation_id="conv-1")

    try:
        set_agent_name("MainAgent")
        with (
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new=AsyncMock(return_value=SimpleNamespace(model=model, policy=SimpleNamespace(mode="platform"))),
            ),
            _patched_response_call(captured_params),
        ):
            await svc.create_response(
                messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
                model=model,
                temperature=1.0,
                stream=True,
                context=context,
                tenant_id="tenant-a",
            )
    finally:
        clear_context()

    assert captured_params.get("prompt_cache_key") == _openai_prompt_cache_key(
        model=model,
        tenant_id="tenant-a",
        agent_name="MainAgent",
    )
    if expected is None:
        assert "prompt_cache_retention" not in captured_params
    else:
        assert captured_params["prompt_cache_retention"] == expected


async def test_create_response_uses_contextvar_conversation_for_xai_cache_key():
    svc = _make_service()

    captured_params: dict = {}
    try:
        set_conversation_id("conversation-from-contextvar")
        with (
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new=AsyncMock(
                    return_value=SimpleNamespace(model="xai/grok-4", policy=SimpleNamespace(mode="platform"))
                ),
            ),
            _patched_response_call(captured_params),
        ):
            await svc.create_response(
                messages=[{"role": "user", "content": "hi"}],
                model="xai/grok-4",
                temperature=1.0,
                stream=True,
                tenant_id="tenant-a",
            )
    finally:
        clear_context()

    assert captured_params.get("prompt_cache_key") == _xai_prompt_cache_key(
        model="xai/grok-4",
        tenant_id="tenant-a",
        conversation_id="conversation-from-contextvar",
    )


async def test_create_response_sub_agent_role_omits_default_reasoning():
    svc = _make_service()

    captured_params: dict = {}
    context = ExecutionContext(call_id="c1", conversation_id="conv-1")

    with _patched_response_call(captured_params):
        await svc.create_response(
            messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "summarize"}],
            model="openai/gpt-5.4",
            temperature=1.0,
            stream=True,
            context=context,
        )

    assert captured_params.get("prompt_cache_key") == _openai_prompt_cache_key(
        model="openai/gpt-5.4",
        tenant_id=None,
        agent_name=None,
    )
    assert "reasoning" not in captured_params
    assert "reasoning_effort" not in captured_params


@contextlib.contextmanager
def _captured_request_snapshot(captured: dict) -> Iterator[None]:
    """Observe the telemetry values recorded for one Responses dispatch."""

    async def _record(**kwargs):
        captured.update(kwargs.get("params") or {})

    with patch("framework.llm.litellm_service.record_llm_request_snapshot", new=AsyncMock(side_effect=_record)):
        yield


@pytest.mark.parametrize("effort", ["low", "high"])
async def test_responses_telemetry_reports_the_effort_actually_sent(effort: str):
    """The Responses path sends the effort inside ``reasoning``, never as ``reasoning_effort``."""
    svc = _make_service()
    captured_params: dict = {}
    captured_snapshot: dict = {}

    with _patched_response_call(captured_params), _captured_request_snapshot(captured_snapshot):
        await svc.create_response(
            messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=1.0,
            stream=True,
            context=ExecutionContext(call_id="c1", conversation_id="conv-1"),
            reasoning=ReasoningConfig(mode="effort", effort=effort),
        )

    assert captured_params["reasoning"]["effort"] == effort
    assert "reasoning_effort" not in captured_params
    # Telemetry must report what was sent, not the never-populated legacy field.
    assert captured_snapshot["reasoning_effort"] == effort


async def test_low_reasoning_is_preserved_under_a_tiny_output_cap():
    """The output cap must not silently change the caller's reasoning choice."""
    svc = _make_service()
    captured_params: dict = {}
    captured_snapshot: dict = {}

    with _patched_response_call(captured_params), _captured_request_snapshot(captured_snapshot):
        await svc.create_response(
            messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=1.0,
            stream=True,
            max_tokens=16,
            context=ExecutionContext(call_id="c1", conversation_id="conv-1"),
            reasoning=ReasoningConfig(mode="effort", effort="low"),
        )

    assert captured_params["reasoning"]["effort"] == "low"
    assert captured_snapshot["reasoning_effort"] == "low"


async def test_a_comfortable_output_cap_keeps_low_reasoning():
    svc = _make_service()
    captured_params: dict = {}

    with _patched_response_call(captured_params):
        await svc.create_response(
            messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=1.0,
            stream=True,
            max_tokens=4096,
            context=ExecutionContext(call_id="c1", conversation_id="conv-1"),
            reasoning=ReasoningConfig(mode="effort", effort="low"),
        )

    assert captured_params["reasoning"]["effort"] == "low"


async def test_higher_explicit_reasoning_survives_a_tiny_output_cap():
    """The guard targets the low default, not a caller who deliberately asked for more."""
    svc = _make_service()
    captured_params: dict = {}

    with _patched_response_call(captured_params):
        await svc.create_response(
            messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=1.0,
            stream=True,
            max_tokens=16,
            context=ExecutionContext(call_id="c1", conversation_id="conv-1"),
            reasoning=ReasoningConfig(mode="effort", effort="high"),
        )

    assert captured_params["reasoning"]["effort"] == "high"


async def test_create_response_maps_json_mode_and_instructs_json():
    svc = _make_service()
    messages = [{"role": "developer", "content": "Use metric units."}, {"role": "user", "content": "hi"}]

    captured_params: dict = {}
    response_format = {"type": "json_object"}
    context = ExecutionContext(call_id="c1", conversation_id="conv-1")

    with _patched_response_call(captured_params):
        await svc.create_response(
            messages=messages,
            model="openai/gpt-5.4",
            temperature=1.0,
            stream=True,
            context=context,
            response_format=response_format,
            verbosity="low",
        )

    assert captured_params["text"] == {"format": response_format, "verbosity": "low"}
    assert captured_params["input"] == [
        {"role": "developer", "content": "Return exactly one JSON object."},
        {"role": "developer", "content": "Use metric units."},
        {"role": "user", "content": "hi"},
    ]


async def test_create_response_converts_chat_json_schema_to_responses_text_format():
    svc = _make_service()

    captured_params: dict = {}
    response_format = strict_json_schema("answer", {"answer": {"type": "string"}}, ["answer"])
    context = ExecutionContext(call_id="c1", conversation_id="conv-1")

    with _patched_response_call(captured_params):
        await svc.create_response(
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=1.0,
            stream=True,
            context=context,
            response_format=response_format,
        )

    assert captured_params["text"]["format"] == {
        "type": "json_schema",
        "name": "answer",
        "schema": response_format["json_schema"]["schema"],
        "strict": True,
    }


async def test_create_response_omits_service_tier_when_none_and_sends_full_history():
    svc = _make_service()

    captured_params: dict = {}
    context = ExecutionContext(call_id="c1", conversation_id="conv-1")

    with _patched_response_call(captured_params):
        await svc.create_response(
            messages=[
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "hello"},
                {"role": "user", "content": "follow-up"},
            ],
            model="openai/gpt-5.4",
            temperature=1.0,
            stream=True,
            context=context,
        )

    assert "service_tier" not in captured_params
    assert "previous_response_id" not in captured_params
    assert [item.get("content") for item in captured_params["input"]] == ["sys", "hi", "hello", "follow-up"]
    assert captured_params["store"] is False


# ---------------------------------------------------------------------------
# create_chat_completion — service_tier plumbing
# ---------------------------------------------------------------------------


async def test_create_chat_completion_forwards_service_tier():
    svc = _make_service()

    captured_kwargs: dict = {}

    with _patched_chat_completion(captured_kwargs):
        await svc.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=False,
            service_tier="flex",
        )

    assert captured_kwargs.get("service_tier") == "flex"


@pytest.mark.parametrize(
    ("model", "retention", "expected"),
    [
        ("openai/gpt-5.4", None, "24h"),
        ("openai/gpt-5.4-2026-03-05", "in_memory", "in_memory"),
        ("openai/gpt-5.5", None, "24h"),
        ("openai/gpt-5.4-mini", None, None),
    ],
)
async def test_create_chat_completion_forwards_openai_prompt_cache_key(monkeypatch, model, retention, expected):
    reset_process_settings(monkeypatch, "OPENAI_PROMPT_CACHE_RETENTION")
    if retention is not None:
        configure_process_settings(monkeypatch, OPENAI_PROMPT_CACHE_RETENTION=retention)
    svc = _make_service()

    captured_kwargs: dict = {}

    try:
        set_agent_name("MainAgent")
        with (
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new=AsyncMock(return_value=SimpleNamespace(model=model, policy=SimpleNamespace(mode="platform"))),
            ),
            _patched_chat_completion(captured_kwargs),
        ):
            await svc.create_chat_completion(
                messages=[{"role": "user", "content": "hi"}],
                model=model,
                temperature=0.7,
                stream=False,
                tenant_id="tenant-a",
            )
    finally:
        clear_context()

    assert captured_kwargs.get("prompt_cache_key") == _openai_prompt_cache_key(
        model=model,
        tenant_id="tenant-a",
        agent_name="MainAgent",
    )
    if expected is None:
        assert "prompt_cache_retention" not in captured_kwargs
    else:
        assert captured_kwargs["prompt_cache_retention"] == expected


async def test_openai_cache_affinity_reaches_expected_wire_contract():
    model = "openai/gpt-5.4"
    conversation_id = "conv-1"
    svc = _make_service()
    captured_kwargs: dict = {}
    clear_context()
    context = ExecutionContext(call_id="c1", conversation_id=conversation_id)

    try:
        set_agent_name("MainAgent")
        with (
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new=AsyncMock(return_value=SimpleNamespace(model=model, policy=SimpleNamespace(mode="platform"))),
            ),
            _patched_chat_completion(captured_kwargs),
        ):
            await svc.create_chat_completion(
                messages=[{"role": "user", "content": "hi"}],
                model=model,
                temperature=0.7,
                stream=False,
                tenant_id="tenant-a",
                context=context,
            )
    finally:
        clear_context()

    assert captured_kwargs["prompt_cache_key"] == _openai_prompt_cache_key(
        model=model, tenant_id="tenant-a", agent_name="MainAgent"
    )
    assert "session_id" not in captured_kwargs


@pytest.mark.parametrize("stream", [False, True])
async def test_xai_chat_cache_header_and_exact_ticks_reach_native_http_adapter(stream: bool):
    """Native HTTP preserves cache affinity and exact receipts in both modes."""
    import httpx
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

    key = _xai_prompt_cache_key(model="xai/grok-4", tenant_id="tenant-a", conversation_id="conversation-a")
    requests = []

    async def capture(request):
        requests.append(request)
        if stream:
            stream_events = [
                {
                    "id": "chat-stream",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": "grok-4",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": "ok"},
                            "finish_reason": None,
                        }
                    ],
                },
                {
                    "id": "chat-stream",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": "grok-4",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                },
                {
                    "id": "chat-stream",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": "grok-4",
                    "choices": [],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2, "cost_in_usd_ticks": 1},
                },
            ]
            body = "\n\n".join(
                [
                    *(f"data: {json.dumps(event)}" for event in stream_events),
                    "data: [DONE]",
                    "",
                ]
            )
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)
        return httpx.Response(
            200,
            json={
                "id": "chat-response",
                "object": "chat.completion",
                "created": 0,
                "model": "grok-4",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2, "cost_in_usd_ticks": 1},
            },
        )

    handler = AsyncHTTPHandler()
    await handler.close()
    handler.client = httpx.AsyncClient(transport=httpx.MockTransport(capture))
    try:
        svc = _make_service()
        context = ExecutionContext(call_id="c1", conversation_id="conversation-a")
        with _patched_service_dependencies(handler, model="xai/grok-4") as usage_recorder:
            result = await svc.create_chat_completion(
                messages=[{"role": "user", "content": "hi"}],
                model="xai/grok-4",
                temperature=0.7,
                stream=stream,
                context=context,
                tenant_id="tenant-a",
            )
            if stream:
                async for _ in result:
                    pass
    finally:
        await handler.close()

    assert len(requests) == 1
    request = requests[0]
    assert request.url == "https://api.x.ai/v1/chat/completions"
    assert usage_recorder.await_count == 1
    assert str(usage_recorder.await_args.kwargs["total_cost_usd"]) == "1E-10"
    assert request.headers["x-grok-conv-id"] == key
    assert request.headers["x-existing-header"] == "keep-me"
    assert "prompt_cache_key" not in json.loads(request.content)
    assert "store" not in json.loads(request.content)


@pytest.mark.parametrize(
    ("tenant_id", "conversation_id"),
    [("", "conversation-a"), ("tenant-a", None)],
    ids=["blank-tenant", "absent-conversation"],
)
async def test_xai_chat_omits_cache_header_without_complete_scope(tenant_id, conversation_id):
    """Incomplete scope never pins unrelated xAI chat requests together."""
    captured_kwargs: dict = {}
    svc = _make_service()
    context = ExecutionContext(call_id="c1", conversation_id=conversation_id)

    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="xai/grok-4", policy=SimpleNamespace(mode="platform"))),
        ),
        _patched_chat_completion(
            captured_kwargs,
            credential_params={"extra_headers": {"x-existing-header": "keep-me"}},
        ),
    ):
        await svc.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="xai/grok-4",
            temperature=0.7,
            stream=False,
            context=context,
            tenant_id=tenant_id,
        )

    assert captured_kwargs["extra_headers"] == {"x-existing-header": "keep-me"}


async def test_xai_chat_uses_contextvar_conversation_for_cache_header():
    """Chat requests retain affinity when conversation scope comes from context."""
    captured_kwargs: dict = {}
    svc = _make_service()
    try:
        set_conversation_id("conversation-from-contextvar")
        with (
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new=AsyncMock(
                    return_value=SimpleNamespace(model="xai/grok-4", policy=SimpleNamespace(mode="platform"))
                ),
            ),
            _patched_chat_completion(captured_kwargs),
        ):
            await svc.create_chat_completion(
                messages=[{"role": "user", "content": "hi"}],
                model="xai/grok-4",
                temperature=0.7,
                stream=False,
                tenant_id="tenant-a",
            )
    finally:
        clear_context()

    assert captured_kwargs["extra_headers"]["x-grok-conv-id"] == _xai_prompt_cache_key(
        model="xai/grok-4",
        tenant_id="tenant-a",
        conversation_id="conversation-from-contextvar",
    )


async def test_xai_responses_cache_key_reaches_pinned_litellm_http_adapter():
    """The service's xAI Responses cache key reaches LiteLLM's HTTP boundary."""
    import httpx
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

    key = _xai_prompt_cache_key(model="xai/grok-4", tenant_id="tenant-a", conversation_id="conversation-a")
    requests = []

    async def capture(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "id": "responses-response",
                "object": "response",
                "created_at": 0,
                "status": "completed",
                "output": [],
                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2, "cost_in_usd_ticks": 1},
            },
        )

    handler = AsyncHTTPHandler()
    await handler.close()
    handler.client = httpx.AsyncClient(transport=httpx.MockTransport(capture))
    try:
        svc = _make_service()
        context = ExecutionContext(call_id="c1", conversation_id="conversation-a")
        with _patched_service_dependencies(handler, model="xai/grok-4"):
            await svc.create_response(
                messages=[{"role": "user", "content": "hi"}],
                tools=[
                    {
                        "type": "function",
                        "function": {"name": "lookup", "parameters": {"type": "object", "properties": {}}},
                    }
                ],
                tool_choice={"type": "function", "function": {"name": "lookup"}},
                model="xai/grok-4",
                temperature=0.7,
                stream=False,
                context=context,
                tenant_id="tenant-a",
            )
    finally:
        await handler.close()

    assert len(requests) == 1
    request = requests[0]
    assert request.url == "https://api.x.ai/v1/responses"
    body = json.loads(request.content)
    assert body["prompt_cache_key"] == key
    assert json.loads(request.content)["tool_choice"] == {"type": "function", "name": "lookup"}
    assert "x-grok-conv-id" not in request.headers


async def test_create_chat_completion_omits_service_tier_for_unsupported_provider(monkeypatch):
    import httpx

    requests = []

    async def transport(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "msg_tier",
                "model": "claude-sonnet-4-6",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        )

    svc = _make_service()
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        monkeypatch.setattr("framework.llm.providers.chat.get_shared_http_client", lambda: client)
        with _patched_chat_completion({}, credential_params={"api_key": "test-key"}):
            await svc.create_chat_completion(
                messages=[{"role": "user", "content": "hi"}],
                model="anthropic/claude-sonnet-4-6",
                temperature=0.7,
                stream=False,
                service_tier="priority",
            )

    assert len(requests) == 1
    assert "service_tier" not in requests[0]
    assert "prompt_cache_key" not in requests[0]
    assert "prompt_cache_retention" not in requests[0]


async def test_create_chat_completion_forwards_supported_verbosity():
    svc = _make_service()

    captured_kwargs: dict = {}

    with _patched_chat_completion(captured_kwargs):
        await svc.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=False,
            verbosity="high",
        )

    # The pinned adapter drops top-level verbosity; extra_body preserves it on the wire.
    assert captured_kwargs["extra_body"]["verbosity"] == "high"


async def test_create_chat_completion_omits_service_tier_when_none():
    svc = _make_service()

    captured_kwargs: dict = {}

    with _patched_chat_completion(captured_kwargs):
        await svc.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=False,
        )

    assert "service_tier" not in captured_kwargs


@pytest.mark.parametrize(("model", "retention"), [("openai/gpt-5.4", "24H"), ("openai/gpt-5.5-pro", "in_memory")])
def test_openai_cache_retention_rejects_invalid_configuration(monkeypatch, model, retention):
    with pytest.raises(ValueError, match="OPENAI_PROMPT_CACHE_RETENTION"):
        configure_process_settings(monkeypatch, OPENAI_PROMPT_CACHE_RETENTION=retention)
        _openai_prompt_cache_retention(model)
