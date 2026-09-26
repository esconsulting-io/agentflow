"""One pricing rule decides whether a model is offered, can be enabled, and can be dispatched.

Real provider responses recorded from paid calls on 2026-09-26 are replayed at
the HTTP boundary through real LiteLLM, the real runtime, PostgreSQL and the
Redis funder authority.
"""

from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
import pytest
import pytest_asyncio
import sqlalchemy as sa

from app.endpoints.llm import _model_option_from_id
from framework.billing.code_pricing import code_catalog_rate_card
from framework.database.connection import get_database
from framework.llm import litellm_service as litellm_service_module
from framework.llm.litellm_service import LiteLLMService, close_llm_counter_redis
from framework.llm.model_registry import ModelSpec, set_catalog_model_specs
from framework.services.tenant_llm_service import get_tenant_llm_service
from framework.utils.async_tasks import drain_background_tasks
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.test_provider_cost_persistence import TEST_REDIS_URL, _create_conversation

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]

_RECORDED = Path(__file__).resolve().parents[1] / "fixtures" / "provider_responses"
_WEATHER_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Get the current weather for a city.",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
    },
}
# Catalog-discovered models with no code-owned spec, shaped as the live catalog
# snapshot carries them: Google's is discovered from LiteLLM metadata without a
# price; OpenRouter's carries OpenRouter's own published per-token price.
_UNPRICED_GEMINI = "gemini/gemini-3.6-flash"
_CATALOG_PRICED_OPENROUTER = "openrouter/meta-llama/llama-4-maverick"


@pytest_asyncio.fixture(autouse=True)
async def _close_runtime_redis_after_test():
    yield
    await close_llm_counter_redis()


def _install_live_catalog_discoveries() -> None:
    set_catalog_model_specs(
        overrides={},
        discovered={
            _UNPRICED_GEMINI: ModelSpec(
                "Gemini 3.6 Flash", 1_048_576, "google", supports_tools=True, released_at="2026-09-26"
            ),
            _CATALOG_PRICED_OPENROUTER: ModelSpec(
                "Meta: Llama 4 Maverick",
                1_048_576,
                "openrouter",
                cost_per_1k_tokens={
                    "input": Decimal("0.0001875"),
                    "output": Decimal("0.0006525"),
                    "cached": None,
                    "cache_write": None,
                },
                supports_tools=True,
                released_at="2025-04-05",
            ),
        },
        snapshot_id="catalog-snapshot-availability-test",
    )


async def _replay(monkeypatch: pytest.MonkeyPatch, fixture: str, *, stream: bool) -> None:
    body = (_RECORDED / fixture).read_bytes()
    content_type = "text/event-stream" if stream else "application/json"
    handler = AsyncHTTPHandler()
    await handler.close()
    handler.client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, headers={"content-type": content_type}, content=body)
        )
    )
    monkeypatch.setattr(litellm_service_module, "_install_shared_http_client_for_request", lambda **_: handler)


async def _run_turn(
    *,
    tenant: str,
    budget_context,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    stream: bool,
) -> str:
    from framework.billing import budget_reservation_release
    from framework.context.tool_context import current_auth_principal

    suffix = uuid4().hex
    user_id = "auth0|catalog-priced-availability"
    conversation_id = f"conv_catalog_priced_{suffix}"
    usage_event_key = f"usage_catalog_priced_{suffix}"
    await _create_conversation(
        conversation_id=conversation_id,
        owner_user_id=canonical_test_user_id(user_id),
        title="Catalog-priced model availability",
    )
    await get_tenant_llm_service().set_model_availability(
        tenant, disabled_providers=[], enabled_models=[model], updated_by=canonical_test_user_id(user_id)
    )
    monkeypatch.setenv("REDIS_URL", TEST_REDIS_URL)
    monkeypatch.setattr(litellm_service_module, "REDIS_URL", TEST_REDIS_URL)
    monkeypatch.setattr(budget_reservation_release, "REDIS_URL", TEST_REDIS_URL)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    token = current_auth_principal.set(
        authenticated_principal_fixture(user_id=user_id, tenant_name=tenant, runtime_budget_context=budget_context)
    )
    try:
        result = await LiteLLMService(default_model=model, enable_overhead_monitoring=False).create_chat_completion(
            messages=[{"role": "user", "content": "What is the weather in Paris? Use the tool."}],
            model=model,
            temperature=0.0,
            stream=stream,
            tools=[_WEATHER_TOOL],
            max_tokens=300,
            tenant_id=tenant,
            context=SimpleNamespace(
                conversation_id=conversation_id,
                call_id=f"call_catalog_priced_{suffix}",
                agent_id="agent_catalog_priced",
                agent_name="MainAgent",
            ),
            usage_event_key=usage_event_key,
        )
        if stream:
            _ = [chunk async for chunk in result]
    finally:
        current_auth_principal.reset(token)
    await drain_background_tasks(timeout=5.0)
    return usage_event_key


async def _usage_row(usage_event_key: str) -> sa.RowMapping:
    database = await get_database()
    async with database.async_session_factory() as session:
        return (
            (
                await session.execute(
                    sa.text(
                        "SELECT input_tokens, output_tokens, reasoning_tokens, cached_tokens, total_cost_usd, "
                        "pricing_basis, success FROM llm_usage_events WHERE usage_event_key = :key"
                    ),
                    {"key": usage_event_key},
                )
            )
            .mappings()
            .one()
        )


@pytest.mark.asyncio
async def test_catalog_only_models_are_offered_enabled_and_dispatched_by_one_pricing_rule(
    processing_tenant: str,
    funded_processing_tenant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catches the model picker, the enable API and dispatch each applying a different pricing rule.

    Live symptoms: ``PUT /llm/config/availability`` rejected ``gemini/gemini-3.6-flash``
    as ``Unavailable enabled model id`` while ``/config/model-options`` listed it as
    available, and a catalog-priced OpenRouter model was offered, then refused
    before dispatch with "This model has no active price list".
    """
    _install_live_catalog_discoveries()

    gemini_option = _model_option_from_id(_UNPRICED_GEMINI)
    with pytest.raises(ValueError, match="Unavailable enabled model id"):
        await get_tenant_llm_service().set_model_availability(
            processing_tenant,
            disabled_providers=[],
            enabled_models=[_UNPRICED_GEMINI],
            updated_by=canonical_test_user_id("auth0|catalog-priced-availability"),
        )
    assert (gemini_option.available, gemini_option.pricing_mode) == (False, "unavailable")

    openrouter_option = _model_option_from_id(_CATALOG_PRICED_OPENROUTER)
    await _replay(monkeypatch, "openrouter_llama_4_maverick_nonstream_tool_call.json", stream=False)
    usage_event_key = await _run_turn(
        tenant=processing_tenant,
        budget_context=funded_processing_tenant[0],
        monkeypatch=monkeypatch,
        model=_CATALOG_PRICED_OPENROUTER,
        stream=False,
    )
    recorded_usage = json.loads(
        (_RECORDED / "openrouter_llama_4_maverick_nonstream_tool_call.json").read_text(), parse_float=Decimal
    )["usage"]
    settled = await _usage_row(usage_event_key)

    assert (openrouter_option.available, openrouter_option.pricing_mode) == (True, "provider_receipt")
    assert (settled["total_cost_usd"], settled["pricing_basis"]["pricing_source"]) == (
        recorded_usage["cost"],
        "provider_receipt",
    )


@pytest.mark.asyncio
async def test_recorded_gemini_tool_call_settles_at_the_code_rate_card_to_the_cent(
    processing_tenant: str,
    funded_processing_tenant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gemini bills thinking tokens as output; the recorded stream must settle exactly that.

    Catches ``thoughtsTokenCount`` being dropped from billed output (it is 68 of
    the 84 output tokens in this real response) or billed at the input rate.
    """
    model = "gemini/gemini-3.5-flash"
    await _replay(monkeypatch, "gemini_3_5_flash_stream_tool_call.sse", stream=True)
    usage_event_key = await _run_turn(
        tenant=processing_tenant,
        budget_context=funded_processing_tenant[0],
        monkeypatch=monkeypatch,
        model=model,
        stream=True,
    )
    recorded = [
        json.loads(line.removeprefix("data: "))
        for line in (_RECORDED / "gemini_3_5_flash_stream_tool_call.sse").read_text().splitlines()
        if line.startswith("data: ")
    ][-1]["usageMetadata"]
    card = code_catalog_rate_card(model=model, provider="google")
    rates = {
        entry.meter: entry.unit_price / entry.unit_size
        for entry in card.entries_for_model_operation(model, "chat_completion")
        if entry.dimensions == {"service_tier": "default", "long_context_tier": "standard"}
    }
    billed_output = recorded["candidatesTokenCount"] + recorded["thoughtsTokenCount"]
    settled = await _usage_row(usage_event_key)

    assert (settled["input_tokens"], settled["output_tokens"], settled["reasoning_tokens"]) == (
        recorded["promptTokenCount"],
        billed_output,
        recorded["thoughtsTokenCount"],
    )
    assert settled["total_cost_usd"] == (
        recorded["promptTokenCount"] * rates["input_tokens"] + billed_output * rates["output_tokens"]
    )
    assert settled["pricing_basis"]["rate_card_source"] == "code_model_catalog"
