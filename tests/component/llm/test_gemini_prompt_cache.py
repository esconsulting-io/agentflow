"""Google Gemini provider-boundary tests.

The direct Gemini adapter exposes Google's ``usageMetadata`` through LiteLLM's
normalised ``Usage`` object.  These tests keep that dependency explicit: a
change in the pinned adapter or AgentFlow accounting must not silently turn a
reported cache hit into full-price input tokens.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import copy
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from litellm.llms.vertex_ai.gemini.vertex_and_google_ai_studio_gemini import VertexGeminiConfig
import pytest

from framework.billing.provider_receipts import provider_for_model, requires_exact_provider_cost_receipt
from framework.llm.litellm_service import (
    LiteLLMService,
    ProviderChargePlan,
    _BudgetReservationBundle,
    _code_catalog_rate_card,
)
from tools.wiki.wiki_tools import load_wiki

pytestmark = [pytest.mark.component, pytest.mark.unit]

_MODEL = "gemini/gemini-2.5-flash"


def _raw_gemini_response() -> dict[str, dict[str, int]]:
    return {
        "usageMetadata": {
            "promptTokenCount": 2200,
            "candidatesTokenCount": 80,
            "totalTokenCount": 2280,
            "cachedContentTokenCount": 160,
        }
    }


def _normalised_gemini_usage():
    return VertexGeminiConfig._calculate_usage(_raw_gemini_response())


def _local_charge_plan() -> ProviderChargePlan:
    provider = provider_for_model(_MODEL) or _MODEL.split("/", 1)[0]
    return ProviderChargePlan(
        installation_id="local-development",
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        provider=provider,
        operation="chat_completion",
        effective_at=datetime(2026, 8, 22, tzinfo=timezone.utc),
        request_dimensions={},
        rate_card=(
            None
            if requires_exact_provider_cost_receipt(_MODEL)
            else _code_catalog_rate_card(
                model=_MODEL,
                provider=provider,
                operation="chat_completion",
            )
        ),
    )


@contextmanager
def _non_stream_dispatch():
    """Stub everything around ``litellm.acompletion`` except AgentFlow's own request assembly."""
    credentials = SimpleNamespace(
        params={},
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        billing_scope_kind="platform",
        pricing_authorization="standard_list",
    )
    with (
        patch("framework.llm.litellm_service.litellm") as mock_litellm,
        patch(
            "framework.llm.litellm_service.resolve_tenant_litellm_credentials", new=AsyncMock(return_value=credentials)
        ),
        patch(
            "framework.llm.litellm_service.capture_provider_charge_plan",
            new=AsyncMock(return_value=_local_charge_plan()),
        ),
        patch(
            "framework.llm.litellm_service.check_and_reserve_tenant_capacity",
            new=AsyncMock(return_value=_BudgetReservationBundle()),
        ),
        patch("framework.llm.litellm_service.record_llm_request_snapshot", new=AsyncMock()),
        patch("framework.llm.litellm_service._record_llm_usage_event", new=AsyncMock()) as usage_event,
        patch("framework.llm.litellm_service.normalize_llm_parameters", side_effect=lambda _model, **params: params),
        patch("framework.llm.litellm_service.start_llm_span", return_value=MagicMock()),
        patch("framework.llm.litellm_service.finish_llm_span"),
        patch("framework.llm.litellm_service.annotate_llmobs_span"),
        patch("framework.llm.litellm_service.annotation_context"),
        patch("framework.llm.litellm_service.build_prompt_metadata", return_value={}),
        patch("framework.llm.litellm_service.build_input_data", return_value=[]),
        patch("framework.llm.litellm_service.start_span"),
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
    ):
        yield mock_litellm, usage_event


@pytest.fixture()
def service() -> LiteLLMService:
    svc = LiteLLMService.__new__(LiteLLMService)
    svc.default_model = _MODEL
    svc.request_timeout = 60
    svc.enable_token_counting = True
    svc.enable_cost_tracking = True
    svc.enable_overhead_monitoring = False
    svc._tenant_llm_service = None
    svc._llm_semaphore = asyncio.BoundedSemaphore(1)
    return svc


@pytest.mark.asyncio
async def test_non_stream_gemini_usage_is_billed_at_cached_rate_without_cache_creation(service):
    """The non-stream path preserves the implicit discount without markers."""
    usage = _normalised_gemini_usage()
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=None))],
        usage=usage,
        model="gemini-2.5-flash",
        service_tier="default",
    )
    with _non_stream_dispatch() as (mock_litellm, usage_event):
        mock_litellm.acompletion = AsyncMock(return_value=response)
        result = await service.create_chat_completion(
            messages=[
                {"role": "system", "content": "stable synthetic prefix"},
                {"role": "user", "content": "first synthetic request"},
            ],
            model=_MODEL,
            temperature=0.7,
            stream=False,
            _resolved_model=SimpleNamespace(model=_MODEL),
        )

    assert result is response
    request = mock_litellm.acompletion.call_args.kwargs
    assert request["messages"] == [
        {"role": "system", "content": "stable synthetic prefix"},
        {"role": "user", "content": "first synthetic request"},
    ]
    assert all("cache_control" not in message for message in request["messages"])
    mock_litellm.acompletion.assert_awaited_once()

    recorded = usage_event.await_args.kwargs
    assert recorded["cached_tokens"] == 160
    assert recorded["cache_write_tokens"] == 0
    assert recorded["input_cost_usd"] == Decimal("0.000612")
    assert recorded["cached_cost_usd"] == Decimal("0.0000048")
    assert recorded["total_cost_usd"] == Decimal("0.0008168")


@pytest.mark.asyncio
async def test_streaming_gemini_usage_is_billed_at_cached_rate(service):
    """The streaming terminal usage path uses the same normalized cache hit."""
    usage = _normalised_gemini_usage()

    async def provider_stream():
        yield SimpleNamespace(
            model="gemini-2.5-flash",
            choices=[SimpleNamespace(delta=SimpleNamespace(content="ok"))],
        )
        yield SimpleNamespace(model="gemini-2.5-flash", choices=[], usage=usage)

    with (
        patch("framework.llm.litellm_service._record_llm_usage_event", new=AsyncMock()) as usage_event,
        patch("framework.llm.litellm_service._emit_llm_histograms_async"),
    ):
        async for _ in service._wrap_stream_with_metrics(
            stream_generator=provider_stream(),
            messages=[],
            model=_MODEL,
            context=None,
            stream=True,
            response_metadata={},
            tenant_id="tenant-123",
            charge_plan=_local_charge_plan(),
        ):
            pass

    usage_event.assert_awaited_once()
    recorded = usage_event.await_args.kwargs
    assert recorded["input_tokens"] == 2200
    assert recorded["output_tokens"] == 80
    assert recorded["total_cost_usd"] == Decimal("0.0008168")
    assert recorded["cached_tokens"] == 160
    assert recorded["cache_write_tokens"] == 0
    assert recorded["cached_cost_usd"] == Decimal("0.0000048")


@pytest.mark.asyncio
async def test_gemini_call_leaves_shared_tool_schemas_as_emitted(service):
    """eval_fcc6bafd7e224ed3bb6bce71: LiteLLM's Gemini adapter rewrote the shared cached
    ``load_wiki`` schema in place (``type: [string, null]`` -> ``anyOf: [{string, nullable}]``),
    so every later OpenAI request in the process was told ``query``/``cursor`` could not be
    null, and gpt-5.4 filled them with ``"/"`` placeholders until its turns ran out."""
    tool_definition = load_wiki.get_tool_definition()
    emitted = copy.deepcopy(tool_definition)
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=None))],
        usage=_normalised_gemini_usage(),
        model="gemini-2.5-flash",
        service_tier="default",
    )

    async def gemini_adapter(**kwargs):
        VertexGeminiConfig()._map_function(kwargs["tools"], {})
        return response

    with _non_stream_dispatch() as (mock_litellm, _usage_event):
        mock_litellm.acompletion = AsyncMock(side_effect=gemini_adapter)
        await service.create_chat_completion(
            messages=[{"role": "user", "content": "read projects/launch.md"}],
            model=_MODEL,
            temperature=0.7,
            tools=[tool_definition],
            stream=False,
            _resolved_model=SimpleNamespace(model=_MODEL),
        )

    mock_litellm.acompletion.assert_awaited_once()
    assert load_wiki.get_tool_definition() == emitted
    assert emitted["function"]["parameters"]["properties"]["query"]["type"] == ["string", "null"]
