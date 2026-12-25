"""Cache-write pricing from provider bytes to the recorded charge and the admission hold.

Reproductions of the 2026-09-26 pricing audit (PR #1592) findings B1, B2 and B3.
The Anthropic stream is a real recorded response (claude-sonnet-4-5, one request
whose system prompt carried a 1h and a 5m cache breakpoint), decoded by the
native Anthropic adapter used in production.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import httpx
import litellm
import pytest

from agentflow_core.budget.request_price_ceiling import estimate_chat_reservation
from agentflow_core.llm.billing.attempt_price_snapshot import snapshot_provider_rate_card
from agentflow_core.llm.billing.provider_charge_plan import ProviderChargePlan, _code_catalog_rate_card
from agentflow_core.llm.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
from agentflow_core.llm.billing.provider_usage_pricing import cost_breakdown_for_exact_model
from agentflow_core.llm.providers.anthropic import AnthropicChatAdapter
from agentflow_core.llm.providers.chat import ChatRequest
from agentflow_core.llm.usage_helpers import extract_cache_tokens, usage_int

_CLAUDE = "anthropic/claude-sonnet-4-5-20250929"
_GEMINI = "gemini/gemini-3.1-pro-preview"
_RECORDED_STREAM = (
    Path(__file__).parents[2] / "fixtures" / "provider_responses" / "anthropic_stream_mixed_ttl_cache_write.sse"
)


def _plan(model: str, provider: str, *, rate_card: ProviderRateCard, cache_ttl: str | None) -> ProviderChargePlan:
    return ProviderChargePlan(
        installation_id="cache-pricing-test",
        billing_scope_id="cache-pricing-test",
        credential_version_id="cache-pricing-test",
        provider=provider,
        operation="chat_completion",
        effective_at=datetime(2026, 9, 26, tzinfo=timezone.utc),
        request_dimensions={"service_tier": "default"},
        rate_card=rate_card,
        requested_cache_write_ttl=cache_ttl,
    )


def _settle(model: str, plan: ProviderChargePlan, usage) -> dict:
    """Provider usage -> AgentFlow meters -> captured card, as stream and non-stream settlement do."""
    cache = extract_cache_tokens(usage)
    breakdown, _ = cost_breakdown_for_exact_model(
        model_name=model,
        requested_model_name=model,
        input_tokens=usage_int(usage, "prompt_tokens") - cache.cache_read_tokens - cache.cache_creation_tokens,
        output_tokens=usage_int(usage, "completion_tokens"),
        cached_tokens=cache.cache_read_tokens,
        cache_write_tokens=cache.cache_creation_tokens,
        service_tier="default",
        cache_write_5m_tokens=cache.cache_write_5m_tokens,
        cache_write_1h_tokens=cache.cache_write_1h_tokens,
        cache_write_ttl_breakdown_present=cache.ttl_breakdown_present,
        usage=usage,
        charge_plan=plan,
    )
    return breakdown


async def _recorded_stream_final_usage(*, ttl_only: bool):
    recorded = _RECORDED_STREAM.read_bytes()
    if ttl_only:
        # The TTL buckets still identify every cache write without the redundant aggregate.
        recorded = recorded.replace(b'"cache_creation_input_tokens":5911,', b"")
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(200, content=recorded, headers={"content-type": "text/event-stream"})
    )
    async with httpx.AsyncClient(transport=transport) as client:
        request = ChatRequest(
            _CLAUDE,
            {
                "messages": [{"role": "user", "content": "Reply with the single word: ok"}],
                "api_key": "recorded-response",
                "max_tokens": 16,
            },
            client,
        )
        stream = await AnthropicChatAdapter().open_stream(request)
        try:
            receipts = [chunk.usage async for chunk in stream if chunk.usage is not None]
        finally:
            await stream.aclose()
    return receipts[-1]


@pytest.mark.parametrize("ttl_only", [False, True])
async def test_streamed_anthropic_cache_writes_are_priced_at_each_recorded_ttl(ttl_only):
    """B1: a streamed turn that wrote 2955 5m and 2956 1h cache tokens is charged 1.25x and 2x input for them.

    Anthropic sends the TTL split only on message_start; LiteLLM's stream usage merge dropped it, so every
    streamed write was priced at the request's priciest marker and still recorded as an exact rate-card charge.
    """
    usage = await _recorded_stream_final_usage(ttl_only=ttl_only)
    if ttl_only:
        assert "cache_creation_input_tokens" not in usage
    plan = _plan(
        _CLAUDE,
        "anthropic",
        rate_card=_code_catalog_rate_card(model=_CLAUDE, provider="anthropic"),
        # The recorded request marked both TTLs, so only the provider split prices it.
        cache_ttl=None,
    )

    breakdown = _settle(_CLAUDE, plan, usage)

    assert (
        breakdown["input_cost_usd"],
        breakdown["cache_write_cost_usd"],
        breakdown["output_cost_usd"],
        breakdown["total_cost_usd"],
        breakdown["execution_charge"].source,
    ) == (
        Decimal("0.000039"),
        Decimal("0.01108125") + Decimal("0.017736"),
        Decimal("0.00006"),
        Decimal("0.02891625"),
        "rate_card",
    )


def test_admission_hold_bounds_a_one_hour_cache_write_turn():
    """B2: the pre-dispatch hold must cover a turn whose input is written to a 1h cache at 2x input.

    Admission priced every input token at the base input rate, reserving $0.315 for a turn that settles at $0.612,
    so concurrent cache-writing turns could overrun both the user and the funder cap.
    """
    rate_card = _code_catalog_rate_card(model=_CLAUDE, provider="anthropic")
    plan = _plan(_CLAUDE, "anthropic", rate_card=rate_card, cache_ttl="1h")
    snapshot = snapshot_provider_rate_card(
        rate_card=rate_card,
        model_name=_CLAUDE,
        operation="chat_completion",
        request_dimensions=plan.request_dimensions,
        ceiling_usd=Decimal(0),
        conservative=False,
    )
    usage = litellm.Usage(
        prompt_tokens=100_000,
        completion_tokens=1000,
        total_tokens=101_000,
        prompt_tokens_details={"cached_tokens": 0, "cache_creation_tokens": 99_000},
    )

    admitted = estimate_chat_reservation(snapshot, input_tokens=100_000, request_params={"max_tokens": 1000})
    settled = _settle(_CLAUDE, plan, usage)

    assert (admitted.ceiling_usd, settled["total_cost_usd"]) == (Decimal("0.615"), Decimal("0.612"))


def test_unpublished_cache_bucket_ceiling_uses_the_card_unit_size():
    """B3: an unpublished cached-read bucket on a per-million card is bounded at 1x input per token.

    The bound hard-coded a per-1k unit size, so on a per-million card the in-memory charge was 1000x too high and
    its line did not match the captured input rate the durable snapshot validates it against.
    """
    rate_card = ProviderRateCard(
        rate_card_id="per-million-card",
        billing_scope_id=None,
        provider="google",
        source="cache-pricing-test",
        source_version="2026-09-01",
        currency="USD",
        effective_from=datetime(2026, 9, 1, tzinfo=timezone.utc),
        entries=tuple(
            ProviderRateEntry(
                model=_GEMINI,
                operation="chat_completion",
                meter=meter,
                unit="token",
                unit_size=Decimal(1_000_000),
                unit_price=Decimal(price),
                dimensions={"service_tier": "default"},
            )
            for meter, price in (("input_tokens", "1.25"), ("output_tokens", "10"))
        ),
    )
    plan = _plan(_GEMINI, "google", rate_card=rate_card, cache_ttl=None)
    snapshot = snapshot_provider_rate_card(
        rate_card=rate_card,
        model_name=_GEMINI,
        operation="chat_completion",
        request_dimensions=plan.request_dimensions,
        ceiling_usd=Decimal(0),
        conservative=False,
    )
    usage = litellm.Usage(
        prompt_tokens=1_000_000,
        completion_tokens=0,
        total_tokens=1_000_000,
        cache_read_input_tokens=1_000_000,
        prompt_tokens_details={"cached_tokens": 1_000_000},
    )

    settled = _settle(_GEMINI, plan, usage)
    (cached_line,) = [line for line in settled["execution_charge"].lines if line.meter == "cached_input_tokens"]

    assert (settled["cached_cost_usd"], settled["execution_charge"].source) == (Decimal("1.25"), "estimated_ceiling")
    assert snapshot.contains_conservative_cache_ceiling_line(cached_line) is True
