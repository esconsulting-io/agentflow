"""Opt-in paid proof that provider-native receipts equal source-rate token math.

Run this together with ``tests/integration/test_provider_cost_persistence.py``:
the canary proves the live provider boundary, while the disposable-PostgreSQL
suite proves the same exact receipt survives AgentFlow persistence and totals.
"""

from __future__ import annotations

from decimal import Decimal
import json
import os

import httpx
import litellm
import pytest

from framework.billing.openrouter_exact_receipt_adapter import install_openrouter_exact_receipt_adapter
from framework.billing.provider_receipts import XAI_USD_TICKS_PER_DOLLAR, provider_cost_receipt

pytestmark = [pytest.mark.system, pytest.mark.real_api, pytest.mark.llm_integration]

_RUN_ENV = "RUN_PAID_PROVIDER_RECEIPT_CANARY"
_OPENROUTER_MODEL = os.getenv("OPENROUTER_RECEIPT_CANARY_MODEL", "openai/gpt-5.4-nano")
_XAI_MODEL = os.getenv("XAI_RECEIPT_CANARY_MODEL", "grok-3-mini")


def _require_paid_canary() -> None:
    if os.getenv(_RUN_ENV, "").lower() != "true":
        pytest.skip(f"set {_RUN_ENV}=true to authorize the minimal paid provider calls")


def _raw_json(response: httpx.Response) -> dict[str, object]:
    response.raise_for_status()
    payload = json.loads(response.content, parse_float=Decimal)
    assert isinstance(payload, dict)
    return payload


def _usage(payload: dict[str, object]) -> dict[str, object]:
    usage = payload.get("usage")
    assert isinstance(usage, dict), "provider response omitted usage"
    return usage


def _integer(value: object, field: str) -> int:
    assert type(value) is int and value >= 0, f"{field} must be a non-negative integer"
    return value


@pytest.mark.asyncio
async def test_openrouter_receipt_equals_public_model_rate_token_math() -> None:
    _require_paid_canary()
    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        pytest.fail("OPENROUTER_API_KEY is required for the authorized paid canary")

    async with httpx.AsyncClient(timeout=60) as client:
        model_response = _raw_json(await client.get("https://openrouter.ai/api/v1/models"))
        response = _raw_json(
            await client.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": _OPENROUTER_MODEL,
                    "messages": [{"role": "user", "content": "Reply with exactly: 1"}],
                    "max_tokens": 1,
                    "temperature": 0,
                },
            )
        )

    data = model_response.get("data")
    assert isinstance(data, list)
    model = next((item for item in data if isinstance(item, dict) and item.get("id") == _OPENROUTER_MODEL), None)
    assert isinstance(model, dict), f"OpenRouter catalog omitted {_OPENROUTER_MODEL}"
    pricing = model.get("pricing")
    assert isinstance(pricing, dict)
    usage = _usage(response)
    prompt_tokens = _integer(usage.get("prompt_tokens"), "usage.prompt_tokens")
    completion_tokens = _integer(usage.get("completion_tokens"), "usage.completion_tokens")
    prompt_details = usage.get("prompt_tokens_details")
    cached_tokens = (
        _integer(prompt_details.get("cached_tokens", 0), "usage.prompt_tokens_details.cached_tokens")
        if isinstance(prompt_details, dict)
        else 0
    )
    prompt_rate = Decimal(str(pricing["prompt"]))
    cached_rate = Decimal(str(pricing.get("input_cache_read", pricing["prompt"])))
    completion_rate = Decimal(str(pricing["completion"]))
    expected = (
        Decimal(prompt_tokens - cached_tokens) * prompt_rate
        + Decimal(cached_tokens) * cached_rate
        + Decimal(completion_tokens) * completion_rate
    )
    actual = usage.get("cost")

    assert type(actual) is Decimal and actual == expected
    assert actual > 0


@pytest.mark.asyncio
async def test_xai_tick_receipt_equals_first_party_model_rate_token_math() -> None:
    _require_paid_canary()
    api_key = os.getenv("XAI_API_KEY")
    if not api_key:
        pytest.fail("XAI_API_KEY is required for the authorized paid canary")

    headers = {"Authorization": f"Bearer {api_key}"}
    async with httpx.AsyncClient(timeout=60, headers=headers) as client:
        models_response = _raw_json(await client.get("https://api.x.ai/v1/language-models"))
        response = _raw_json(
            await client.post(
                "https://api.x.ai/v1/chat/completions",
                json={
                    "model": _XAI_MODEL,
                    "messages": [{"role": "user", "content": "Reply with exactly: 1"}],
                    "max_tokens": 1,
                    "temperature": 0,
                },
            )
        )

    models = models_response.get("models")
    assert isinstance(models, list)
    model = next((item for item in models if isinstance(item, dict) and item.get("id") == _XAI_MODEL), None)
    assert isinstance(model, dict), f"xAI catalog omitted {_XAI_MODEL}"
    usage = _usage(response)
    prompt_tokens = _integer(usage.get("prompt_tokens"), "usage.prompt_tokens")
    completion_tokens = _integer(usage.get("completion_tokens"), "usage.completion_tokens")
    prompt_details = usage.get("prompt_tokens_details")
    cached_tokens = (
        _integer(prompt_details.get("cached_tokens", 0), "usage.prompt_tokens_details.cached_tokens")
        if isinstance(prompt_details, dict)
        else 0
    )
    expected_ticks = (
        (prompt_tokens - cached_tokens) * _integer(model.get("prompt_text_token_price"), "prompt token price")
        + cached_tokens * _integer(model.get("cached_prompt_text_token_price"), "cached prompt token price")
        + completion_tokens * _integer(model.get("completion_text_token_price"), "completion token price")
    )
    actual_ticks = _integer(usage.get("cost_in_usd_ticks"), "usage.cost_in_usd_ticks")

    assert actual_ticks == expected_ticks
    assert Decimal(actual_ticks) / XAI_USD_TICKS_PER_DOLLAR > 0


@pytest.mark.asyncio
async def test_openrouter_streamed_receipt_survives_the_litellm_stream_wrapper() -> None:
    """LiteLLM rebuilds streamed chunks; the exact receipt must still arrive with them."""
    _require_paid_canary()
    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        pytest.fail("OPENROUTER_API_KEY is required for the authorized paid canary")

    install_openrouter_exact_receipt_adapter()
    requested_model = f"openrouter/{_OPENROUTER_MODEL}"
    stream = await litellm.acompletion(
        model=requested_model,
        api_key=api_key,
        messages=[{"role": "user", "content": "Reply with exactly: 1"}],
        max_tokens=1,
        temperature=0,
        stream=True,
        stream_options={"include_usage": True},
    )

    receipts = []
    async for chunk in stream:
        receipt = provider_cost_receipt(
            requested_model_name=requested_model,
            result=chunk,
            usage=getattr(chunk, "usage", None),
        )
        if receipt is not None:
            receipts.append(receipt)

    assert receipts, "no streamed chunk carried OpenRouter's exact cost receipt"
    assert type(receipts[-1].total_cost_usd) is Decimal
    assert receipts[-1].total_cost_usd > 0
