"""Unit tests for the OpenAI/xAI Responses API parameter tuning PR.

Covers:

- ``service_tier`` and ``store`` plumbing through ``create_response``
- ``service_tier`` plumbing through ``create_chat_completion``
- ``AGENTFLOW_CHAT_SERVICE_TIER`` / ``AGENTFLOW_BACKGROUND_SERVICE_TIER``
  env-var resolution with validation + warn-once fallback
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from framework.llm import litellm_service
from framework.llm.litellm_service import (
    LiteLLMService,
    _resolve_service_tier,
    get_background_service_tier,
    get_chat_service_tier,
)
from framework.models.executable import ExecutionContext

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset_warn_once():
    litellm_service._LOGGED_INVALID_SERVICE_TIERS.clear()
    yield
    litellm_service._LOGGED_INVALID_SERVICE_TIERS.clear()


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


@pytest.mark.parametrize("value", ["AUTO", "Priority", "  flex  "])
def test_resolve_service_tier_case_and_whitespace_insensitive(monkeypatch, value):
    monkeypatch.setenv("TEST_TIER", value)
    assert _resolve_service_tier("TEST_TIER") == value.strip().lower()


def test_resolve_service_tier_unset_returns_none(_clear_tier_env):
    assert _resolve_service_tier("TEST_TIER_MISSING") is None


def test_resolve_service_tier_invalid_value_returns_none_and_warns_once(monkeypatch):
    monkeypatch.setenv("TEST_TIER", "turbo")
    assert _resolve_service_tier("TEST_TIER") is None
    assert "TEST_TIER" in litellm_service._LOGGED_INVALID_SERVICE_TIERS

    # Subsequent reads still return None but do not re-warn.
    assert _resolve_service_tier("TEST_TIER") is None


def test_get_chat_service_tier_reads_chat_env(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_CHAT_SERVICE_TIER", "priority")
    assert get_chat_service_tier() == "priority"


def test_get_background_service_tier_reads_background_env(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_BACKGROUND_SERVICE_TIER", "flex")
    assert get_background_service_tier() == "flex"


def test_get_service_tier_returns_none_when_unset(_clear_tier_env):
    assert get_chat_service_tier() is None
    assert get_background_service_tier() is None


# ---------------------------------------------------------------------------
# create_response — service_tier + store plumbing
# ---------------------------------------------------------------------------


def _make_service() -> LiteLLMService:
    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = "openai/gpt-5.4"
    svc.request_timeout = 60
    svc.enable_token_counting = True
    svc.enable_cost_tracking = False
    svc.enable_overhead_monitoring = False
    svc._tenant_llm_service = None
    svc._llm_semaphore = asyncio.Semaphore(1)
    return svc


async def _fake_aresponses_stream():
    return iter(())


@pytest.mark.asyncio
async def test_create_response_forwards_service_tier_and_store():
    svc = _make_service()

    captured_params: dict = {}

    async def _fake_aresponses(**kwargs):
        captured_params.update(kwargs)
        return iter(())  # empty stream

    context = ExecutionContext(call_id="c1", conversation_id="conv-1")

    with (
        patch("framework.llm.litellm_service._litellm_any") as mock_litellm_any,
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llm_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
        patch("framework.llm.litellm_service.resolve_tenant_api_key", new=AsyncMock(return_value=None)),
        patch("framework.llm.litellm_service.check_and_reserve_tenant_capacity", new=AsyncMock()),
        patch("framework.llm.litellm_service.record_tenant_spend", new=AsyncMock()),
    ):
        mock_litellm_any.aresponses = AsyncMock(side_effect=_fake_aresponses)
        await svc.create_response(
            messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=1.0,
            stream=True,
            context=context,
            service_tier="priority",
            store=True,
        )

    assert captured_params.get("service_tier") == "priority"
    assert captured_params.get("store") is True


@pytest.mark.asyncio
async def test_create_response_omits_service_tier_and_store_when_none(monkeypatch):
    monkeypatch.delenv("LLM_RESPONSES_STORE", raising=False)
    svc = _make_service()

    captured_params: dict = {}

    async def _fake_aresponses(**kwargs):
        captured_params.update(kwargs)
        return iter(())

    context = ExecutionContext(call_id="c1", conversation_id="conv-1")

    with (
        patch("framework.llm.litellm_service._litellm_any") as mock_litellm_any,
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llm_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
        patch("framework.llm.litellm_service.resolve_tenant_api_key", new=AsyncMock(return_value=None)),
        patch("framework.llm.litellm_service.check_and_reserve_tenant_capacity", new=AsyncMock()),
        patch("framework.llm.litellm_service.record_tenant_spend", new=AsyncMock()),
    ):
        mock_litellm_any.aresponses = AsyncMock(side_effect=_fake_aresponses)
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


# ---------------------------------------------------------------------------
# create_chat_completion — service_tier plumbing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_chat_completion_forwards_service_tier():
    svc = _make_service()

    captured_kwargs: dict = {}
    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )

    async def _fake_acompletion(**kwargs):
        captured_kwargs.update(kwargs)
        return fake_response

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llm_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
        patch("framework.llm.litellm_service.resolve_tenant_api_key", new=AsyncMock(return_value=None)),
        patch("framework.llm.litellm_service.check_and_reserve_tenant_capacity", new=AsyncMock()),
        patch("framework.llm.litellm_service.record_tenant_spend", new=AsyncMock()),
    ):
        mock_litellm.acompletion = AsyncMock(side_effect=_fake_acompletion)
        await svc.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=False,
            service_tier="flex",
        )

    assert captured_kwargs.get("service_tier") == "flex"


@pytest.mark.asyncio
async def test_create_chat_completion_omits_service_tier_when_none():
    svc = _make_service()

    captured_kwargs: dict = {}
    fake_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )

    async def _fake_acompletion(**kwargs):
        captured_kwargs.update(kwargs)
        return fake_response

    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _m, **p: p),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llm_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.observability.tracing.start_span"),
        patch("framework.observability.metrics.MetricsClient.get"),
        patch("framework.llm.litellm_service.resolve_tenant_api_key", new=AsyncMock(return_value=None)),
        patch("framework.llm.litellm_service.check_and_reserve_tenant_capacity", new=AsyncMock()),
        patch("framework.llm.litellm_service.record_tenant_spend", new=AsyncMock()),
    ):
        mock_litellm.acompletion = AsyncMock(side_effect=_fake_acompletion)
        await svc.create_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5.4",
            temperature=0.7,
            stream=False,
        )

    assert "service_tier" not in captured_kwargs
