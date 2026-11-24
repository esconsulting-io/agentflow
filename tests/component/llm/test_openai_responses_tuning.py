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

import asyncio
from collections.abc import Iterator
import contextlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import litellm
from litellm.llms.openrouter.chat.transformation import OpenrouterConfig
import pytest

from framework.context.tool_context import clear_context, set_agent_name, set_conversation_id
from framework.llm import service_tier as service_tier_module
from framework.llm._prompt_cache import (
    _openai_prompt_cache_key,
    _openai_prompt_cache_retention,
    _openrouter_prompt_cache_key,
    _xai_prompt_cache_key,
)
from framework.llm.litellm_service import LiteLLMService
from framework.llm.reasoning import ReasoningConfig
from framework.llm.response_formats import strict_json_schema
from framework.llm.service_tier import (
    _resolve_service_tier,
    get_background_service_tier,
    get_chat_service_tier,
    service_tier_for_model,
)
from framework.models.executable import ExecutionContext
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset_warn_once():
    service_tier_module._LOGGED_UNSUPPORTED_SERVICE_TIER_PROVIDERS.clear()
    yield
    service_tier_module._LOGGED_UNSUPPORTED_SERVICE_TIER_PROVIDERS.clear()


@pytest.fixture()
def _clear_tier_env(monkeypatch):
    monkeypatch.delenv("AGENTFLOW_CHAT_SERVICE_TIER", raising=False)
    monkeypatch.delenv("AGENTFLOW_BACKGROUND_SERVICE_TIER", raising=False)
    yield


# ---------------------------------------------------------------------------
# _resolve_service_tier
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["auto", "default", "flex", "priority"])
def test_resolve_service_tier_accepts_valid_values(monkeypatch, value):
    monkeypatch.setenv("TEST_TIER", value)
    assert _resolve_service_tier("TEST_TIER") == value


@pytest.mark.parametrize("value", ["AUTO", "Priority", " flex "])
def test_resolve_service_tier_rejects_non_canonical_values(monkeypatch, value):
    monkeypatch.setenv("TEST_TIER", value)
    with pytest.raises(ValueError, match="TEST_TIER"):
        _resolve_service_tier("TEST_TIER")


def test_resolve_service_tier_unset_returns_none(_clear_tier_env):
    assert _resolve_service_tier("TEST_TIER_MISSING") is None


def test_resolve_service_tier_invalid_value_raises(monkeypatch):
    monkeypatch.setenv("TEST_TIER", "turbo")
    with pytest.raises(ValueError, match="TEST_TIER='turbo' is not a supported service_tier"):
        _resolve_service_tier("TEST_TIER")


def test_get_chat_service_tier_reads_chat_env(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_CHAT_SERVICE_TIER", "priority")
    assert get_chat_service_tier() == "priority"


def test_get_background_service_tier_reads_background_env(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_BACKGROUND_SERVICE_TIER", "flex")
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
    svc.enable_token_counting = True
    svc.enable_cost_tracking = False
    svc._tenant_llm_service = None
    svc._llm_semaphore = asyncio.Semaphore(1)
    return svc


async def _openrouter_wire_request(captured_kwargs: dict) -> dict:
    """Run captured service params through LiteLLM's pinned OpenRouter adapter."""
    params = dict(captured_kwargs)
    request_model = params.pop("model")
    messages = params.pop("messages")
    params.pop("drop_params", None)
    model = request_model.removeprefix("openrouter/")
    optional_params = litellm.get_optional_params(
        model=model,
        custom_llm_provider="openrouter",
        drop_params=True,
        messages=messages,
        **params,
    )
    return await OpenrouterConfig().async_transform_request(
        model=model,
        messages=messages,
        optional_params=optional_params,
        litellm_params={},
        headers={},
    )


@contextlib.contextmanager
def _patched_response_call(captured_params: dict) -> Iterator[None]:
    async def _fake_aresponses(**kwargs):
        captured_params.update(kwargs)

        async def _empty_stream():
            if False:  # pragma: no cover - keeps the fixture an async iterator.
                yield None

        return _empty_stream()

    with (
        patch("framework.llm.litellm_service._litellm_any") as mock_litellm_any,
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
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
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

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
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
        patch(
            "framework.llm.litellm_service._install_shared_http_client_for_request",
            return_value=handler,
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model=model)),
        ),
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials",
            new=AsyncMock(
                return_value=ResolvedLiteLLMCredentials(
                    params={
                        "api_key": "synthetic-xai-key",
                        "api_base": "https://api.x.ai/v1",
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
        patch("framework.llm.litellm_service.record_llm_usage_event", new=AsyncMock()),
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
        yield


@pytest.mark.asyncio
async def test_create_response_forwards_service_tier_and_store(monkeypatch):
    monkeypatch.setenv("LLM_RESPONSES_STORE", "true")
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
            service_tier="priority",
        )

    assert captured_params.get("service_tier") == "priority"
    assert captured_params.get("store") is True


@pytest.mark.parametrize(
    ("model", "retention", "expected"),
    [
        ("openai/gpt-5.4", None, "24h"),
        ("openai/gpt-5.4-2026-03-05", "in_memory", "in_memory"),
        ("openai/gpt-5.4-mini", None, None),
    ],
)
@pytest.mark.asyncio
async def test_create_response_forwards_openai_prompt_cache_key(monkeypatch, model, retention, expected):
    monkeypatch.delenv("OPENAI_PROMPT_CACHE_RETENTION", raising=False)
    if retention is not None:
        monkeypatch.setenv("OPENAI_PROMPT_CACHE_RETENTION", retention)
    svc = _make_service()

    captured_params: dict = {}
    context = ExecutionContext(call_id="c1", conversation_id="conv-1")

    try:
        set_agent_name("MainAgent")
        with (
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new=AsyncMock(return_value=SimpleNamespace(model=model)),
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


@pytest.mark.asyncio
async def test_create_response_uses_contextvar_conversation_for_xai_cache_key():
    svc = _make_service()

    captured_params: dict = {}
    try:
        set_conversation_id("conversation-from-contextvar")
        with (
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new=AsyncMock(return_value=SimpleNamespace(model="xai/grok-4")),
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
async def test_low_reasoning_is_disabled_under_a_tiny_output_cap():
    """Hidden reasoning bills against max_output_tokens; a tiny cap would return nothing."""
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

    assert captured_params["reasoning"]["effort"] == "none"
    assert captured_snapshot["reasoning_effort"] == "none"


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_response_id", [None, "resp_prior_text"])
async def test_create_response_maps_json_mode_and_instructs_json_with_or_without_chaining(previous_response_id):
    svc = _make_service()
    messages = [{"role": "user", "content": "hi"}]
    if previous_response_id is not None:
        messages = [
            {"role": "user", "content": "Earlier prompt"},
            {"role": "assistant", "content": "Earlier reply"},
            *messages,
        ]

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
            response_metadata={"previous_response_id": previous_response_id},
        )

    assert captured_params["text"] == {"format": response_format, "verbosity": "low"}
    assert captured_params["input"] == [
        {"role": "developer", "content": "Return exactly one JSON object."},
        {"role": "user", "content": "hi"},
    ]


@pytest.mark.asyncio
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


@pytest.mark.asyncio
async def test_create_response_omits_service_tier_and_store_when_none(monkeypatch):
    monkeypatch.delenv("LLM_RESPONSES_STORE", raising=False)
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
            response_metadata={"previous_response_id": "resp_prev"},
        )

    assert "service_tier" not in captured_params
    assert captured_params["previous_response_id"] == "resp_prev"
    assert "store" not in captured_params


@pytest.mark.asyncio
async def test_create_response_rejects_chain_pointer_when_responses_are_not_stored(monkeypatch):
    monkeypatch.setenv("LLM_RESPONSES_STORE", "false")
    svc = _make_service()

    captured_params: dict = {}
    context = ExecutionContext(call_id="c1", conversation_id="conv-1")

    with (
        _patched_response_call(captured_params),
        pytest.raises(ValueError, match="previous_response_id cannot be sent while LLM_RESPONSES_STORE"),
    ):
        await svc.create_response(
            messages=[{"role": "user", "content": "follow-up"}],
            model="openai/gpt-5.4",
            temperature=1.0,
            stream=True,
            context=context,
            response_metadata={"previous_response_id": "resp_prev"},
        )

    assert captured_params == {}


# ---------------------------------------------------------------------------
# create_chat_completion — service_tier plumbing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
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
        ("openai/gpt-5.4-mini", None, None),
    ],
)
@pytest.mark.asyncio
async def test_create_chat_completion_forwards_openai_prompt_cache_key(monkeypatch, model, retention, expected):
    monkeypatch.delenv("OPENAI_PROMPT_CACHE_RETENTION", raising=False)
    if retention is not None:
        monkeypatch.setenv("OPENAI_PROMPT_CACHE_RETENTION", retention)
    svc = _make_service()

    captured_kwargs: dict = {}

    try:
        set_agent_name("MainAgent")
        with (
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new=AsyncMock(return_value=SimpleNamespace(model=model)),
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model, conversation_id, expected_field",
    [
        ("openrouter/openai/gpt-5.4", "conv-1", "session_id"),
        ("openrouter/openai/gpt-5.4", None, "prompt_cache_key"),
        ("openrouter/openai/gpt-5.4", "", "prompt_cache_key"),
        ("openai/gpt-5.4", "conv-1", "prompt_cache_key"),
    ],
    ids=["openrouter-conversation", "openrouter-stateless", "openrouter-empty-conversation", "direct-openai"],
)
async def test_provider_cache_affinity_reaches_expected_wire_contract(model, conversation_id, expected_field):
    """Provider-specific cache affinity is emitted at the correct request boundary."""
    svc = _make_service()
    captured_kwargs: dict = {}
    clear_context()
    context = ExecutionContext(call_id="c1", conversation_id=conversation_id)

    try:
        set_agent_name("MainAgent")
        with (
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new=AsyncMock(return_value=SimpleNamespace(model=model)),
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

    if model.startswith("openrouter/"):
        assert "prompt_cache_retention" not in captured_kwargs
        wire_request = await _openrouter_wire_request(captured_kwargs)
        expected_key = _openrouter_prompt_cache_key(
            model=model,
            tenant_id="tenant-a",
            agent_name="MainAgent",
            conversation_id=conversation_id,
        )
        assert "prompt_cache_retention" not in wire_request
    else:
        wire_request = captured_kwargs
        expected_key = _openai_prompt_cache_key(
            model=model,
            tenant_id="tenant-a",
            agent_name="MainAgent",
        )

    assert wire_request[expected_field] == expected_key
    unexpected_field = "prompt_cache_key" if expected_field == "session_id" else "session_id"
    assert unexpected_field not in wire_request
    assert len(wire_request[expected_field]) <= 256


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_xai_chat_cache_header_reaches_pinned_litellm_http_adapter(stream: bool):
    """The service's xAI cache key reaches LiteLLM's HTTP boundary for both modes."""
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
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                },
            ]
            body = "\n".join(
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
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    handler = AsyncHTTPHandler()
    await handler.close()
    handler.client = httpx.AsyncClient(transport=httpx.MockTransport(capture))
    try:
        svc = _make_service()
        context = ExecutionContext(call_id="c1", conversation_id="conversation-a")
        with _patched_service_dependencies(handler, model="xai/grok-4"):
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
    assert request.headers["x-grok-conv-id"] == key
    assert request.headers["x-existing-header"] == "keep-me"
    assert "prompt_cache_key" not in json.loads(request.content)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tenant_id", "conversation_id"),
    [("", "conversation-a"), ("tenant-a", "")],
    ids=["blank-tenant", "blank-conversation"],
)
async def test_xai_chat_omits_cache_header_without_complete_scope(tenant_id, conversation_id):
    """Incomplete scope never pins unrelated xAI chat requests together."""
    captured_kwargs: dict = {}
    svc = _make_service()
    context = ExecutionContext(call_id="c1", conversation_id=conversation_id)

    with (
        patch(
            "framework.llm.litellm_service.resolve_tenant_model",
            new=AsyncMock(return_value=SimpleNamespace(model="xai/grok-4")),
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


@pytest.mark.asyncio
async def test_xai_chat_uses_contextvar_conversation_for_cache_header():
    """Chat requests retain affinity when conversation scope comes from context."""
    captured_kwargs: dict = {}
    svc = _make_service()
    try:
        set_conversation_id("conversation-from-contextvar")
        with (
            patch(
                "framework.llm.litellm_service.resolve_tenant_model",
                new=AsyncMock(return_value=SimpleNamespace(model="xai/grok-4")),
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


@pytest.mark.asyncio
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
                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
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
    assert "x-grok-conv-id" not in request.headers


@pytest.mark.asyncio
async def test_create_chat_completion_omits_service_tier_for_unsupported_provider():
    svc = _make_service()

    captured_kwargs: dict = {}

    with _patched_chat_completion(captured_kwargs):
        await svc.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="anthropic/claude-sonnet-4-6",
            temperature=0.7,
            stream=False,
            service_tier="priority",
        )

    assert "service_tier" not in captured_kwargs
    assert "prompt_cache_key" not in captured_kwargs
    assert "prompt_cache_retention" not in captured_kwargs


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.parametrize("retention", ["1h", "", "24H"])
def test_openai_cache_retention_rejects_invalid_configuration(monkeypatch, retention):
    monkeypatch.setenv("OPENAI_PROMPT_CACHE_RETENTION", retention)
    with pytest.raises(ValueError, match="OPENAI_PROMPT_CACHE_RETENTION must be"):
        _openai_prompt_cache_retention("openai/gpt-5.4")
