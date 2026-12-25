"""Admission estimates price the request, not the model's unused capacity."""

from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path

import pytest

from agentflow_core.usage_contracts.attempt_price_snapshot import AttemptPriceRate
from tests.fixtures.provider_prices import captured_chat_price_snapshot


def _tts_snapshot():
    return replace(
        captured_chat_price_snapshot(),
        provider="xai",
        model_name="xai/tts",
        operation="tts",
        rates=(
            AttemptPriceRate(
                meter="input_characters",
                unit="character",
                unit_size=Decimal(1000000),
                unit_price=Decimal(15),
                rate_entry_id="tts-input",
            ),
        ),
    )


@pytest.mark.parametrize(
    "text,expected", [("Hello.", "0.00009"), ("Café — 東京 👩‍💻", "0.00042"), ("e\u0301", "0.000045")]
)
def test_xai_tts_admission_bounds_unicode_input_using_captured_character_price(text, expected):
    from agentflow_core.llm.billing.request_price_ceiling import price_request_reservation

    snapshot = _tts_snapshot()
    reservation = price_request_reservation(snapshot, context_window=None, request_params={"text": text})
    assert reservation.ceiling_usd == Decimal(expected)
    assert reservation.conservative is True
    assert reservation.rates == snapshot.rates


@pytest.mark.parametrize("text", [None, "", ["hello"], "\ud800"])
def test_xai_tts_admission_rejects_missing_or_invalid_text(text):
    from agentflow_core.budget.funder_authority import AuthorityUnavailable
    from agentflow_core.llm.billing.request_price_ceiling import price_request_reservation

    with pytest.raises(AuthorityUnavailable, match="TTS admission requires"):
        price_request_reservation(_tts_snapshot(), context_window=None, request_params={"text": text})


def test_xai_tts_admission_rejects_unsupported_providers_and_billable_meters():
    from agentflow_core.budget.funder_authority import AuthorityUnavailable
    from agentflow_core.llm.billing.request_price_ceiling import price_request_reservation

    snapshot = _tts_snapshot()
    with pytest.raises(AuthorityUnavailable, match="no certified admission bound"):
        price_request_reservation(
            replace(snapshot, provider="other"), context_window=None, request_params={"text": "a"}
        )
    unsupported = replace(snapshot.rates[0], meter="output_seconds", unit="second")
    with pytest.raises(AuthorityUnavailable, match="unsupported billable meter"):
        price_request_reservation(
            replace(snapshot, rates=(*snapshot.rates, unsupported)), context_window=None, request_params={"text": "a"}
        )


@pytest.mark.parametrize(
    "query,documents,expected",
    [
        ("a" * 50, ["d" * 100] * 100, "0.002"),
        ("a" * 50, ["d" * 100] * 101, "0.004"),
        ("a" * 50, ["d" * 50000], "0.004"),
        ("a" * 50, ["é" * 500] * 50, "0.004"),
        ("a" * 500, ["d" * 8000], "0.16"),
    ],
)
def test_rerank_admission_bounds_automatic_chunks_and_repeated_query(query, documents, expected):
    from agentflow_core.llm.billing.attempt_price_snapshot import snapshot_provider_rate_card
    from agentflow_core.llm.billing.code_pricing import code_catalog_rate_card
    from agentflow_core.llm.billing.request_price_ceiling import price_request_reservation

    model = "cohere/rerank-v4.0-fast"
    snapshot = snapshot_provider_rate_card(
        rate_card=code_catalog_rate_card(model=model, provider="cohere", operation="rerank"),
        model_name=model,
        operation="rerank",
        request_dimensions={},
        ceiling_usd=Decimal(0),
        conservative=False,
    )
    estimate = price_request_reservation(
        snapshot, context_window=None, request_params={"query": query, "documents": documents}
    )
    assert estimate.ceiling_usd == Decimal(expected)
    assert estimate.conservative is True
    assert estimate.rates == snapshot.rates


@pytest.mark.parametrize("documents", [[], [""], [{"text": "unbounded format"}], ["d"] * 1001])
def test_rerank_admission_rejects_unbounded_document_shapes(documents):
    from agentflow_core.budget.funder_authority import AuthorityUnavailable
    from agentflow_core.llm.billing.request_price_ceiling import price_request_reservation

    snapshot = replace(captured_chat_price_snapshot(), provider="cohere", operation="rerank")
    with pytest.raises(AuthorityUnavailable, match="Rerank admission"):
        price_request_reservation(snapshot, context_window=None, request_params={"query": "q", "documents": documents})


@pytest.mark.parametrize("input_tokens,expected", [(1000, "0.00225"), (200000, "0.052"), (200001, "0.602003")])
def test_chat_estimate_uses_request_input_tier_and_explicit_wire_output_limit(input_tokens, expected):
    from agentflow_core.budget.request_price_ceiling import estimate_chat_reservation

    snapshot = captured_chat_price_snapshot()
    long_input = AttemptPriceRate(
        meter="input_tokens",
        unit="token",
        unit_size=Decimal(1000000),
        unit_price=Decimal(3),
        rate_entry_id="long-input",
        dimensions={"long_context_tier": "above_200000_tokens"},
    )
    snapshot = replace(snapshot, rates=(*snapshot.rates, long_input), conservative=False)
    certified = estimate_chat_reservation(
        snapshot, input_tokens=input_tokens, request_params={"max_completion_tokens": 1000}
    )
    assert certified.ceiling_usd == Decimal(expected)
    assert certified.conservative is False
    assert certified.rates == snapshot.rates
    assert certified.model_name == snapshot.model_name
    assert certified.digest != snapshot.digest


@pytest.mark.parametrize("model,provider", [("gemini/gemini-3.5-flash", "google"), ("xai/grok-4", "xai")])
def test_chat_estimate_covers_every_catalog_priced_provider(model, provider):
    """An unestimated chat dispatches unbound and forces the funder authority into rebuild."""
    from agentflow_core.budget.request_price_ceiling import estimate_chat_reservation
    from agentflow_core.llm.billing.attempt_price_snapshot import snapshot_provider_rate_card
    from agentflow_core.llm.billing.code_pricing import code_catalog_rate_card

    snapshot = snapshot_provider_rate_card(
        rate_card=code_catalog_rate_card(model=model, provider=provider),
        model_name=model,
        operation="chat_completion",
        request_dimensions={"service_tier": "default"},
        ceiling_usd=Decimal(0),
        conservative=False,
    )
    prices = {
        rate.meter: rate.unit_price / rate.unit_size
        for rate in snapshot.rates
        if rate.dimensions.get("long_context_tier") == "standard"
    }

    estimate = estimate_chat_reservation(snapshot, input_tokens=1000, request_params={"max_tokens": 100})

    assert estimate.ceiling_usd == 1000 * prices["input_tokens"] + 100 * prices["output_tokens"]
    assert estimate.conservative is False


def test_openrouter_receipt_priced_hold_reserves_at_openrouter_published_rates():
    """Catches an OpenRouter hold sized from a stale rate card: DeepSeek V4 Flash reserved ~0.42x its real price.

    Settlement uses OpenRouter's receipt, so only this admission estimate bounds what a call may take from the
    per-run and monthly caps. The expected prices come from OpenRouter's published 2026-09-27 pricing fixture.
    """
    from agentflow_core.budget.request_price_ceiling import estimate_chat_reservation
    from agentflow_core.llm.billing.attempt_price_snapshot import snapshot_provider_rate_card
    from agentflow_core.llm.billing.code_pricing import code_catalog_rate_card

    fixture = Path(__file__).parents[3] / "fixtures" / "openrouter_catalog_models_20260927.json"
    published = next(
        entry["pricing"]
        for entry in json.loads(fixture.read_text())["data"]
        if entry["id"] == "deepseek/deepseek-v4-flash"
    )
    # Same snapshot the receipt-priced dispatch path captures before Redis admission.
    snapshot = snapshot_provider_rate_card(
        rate_card=code_catalog_rate_card(model="openrouter/deepseek/deepseek-v4-flash", provider="openrouter"),
        model_name="openrouter/deepseek/deepseek-v4-flash",
        operation="chat_completion",
        request_dimensions={"service_tier": "default"},
        ceiling_usd=Decimal(0),
        conservative=False,
    )

    hold = estimate_chat_reservation(snapshot, input_tokens=12000, request_params={"max_tokens": 4096})

    assert hold.ceiling_usd == 12000 * Decimal(published["prompt"]) + 4096 * Decimal(published["completion"])


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"max_tokens": None},
        {"max_tokens": True},
        {"max_tokens": -1},
        {"max_tokens": 100, "n": 2},
        {"max_tokens": 100, "tools": [{"type": "web_search_preview"}]},
    ],
)
def test_chat_ceiling_refuses_unbounded_or_separately_billed_requests(params):
    from agentflow_core.budget.funder_authority import AuthorityUnavailable
    from agentflow_core.budget.request_price_ceiling import estimate_chat_reservation

    with pytest.raises(AuthorityUnavailable):
        estimate_chat_reservation(captured_chat_price_snapshot(), input_tokens=1000, request_params=params)


def test_chat_ceiling_rounds_up_not_down_and_refuses_unknown_meters():
    from agentflow_core.budget.funder_authority import AuthorityUnavailable
    from agentflow_core.budget.request_price_ceiling import estimate_chat_reservation

    snapshot = captured_chat_price_snapshot()
    snapshot = replace(
        snapshot,
        rates=tuple(
            replace(rate, unit_price=Decimal("0.251")) if rate.meter == "input_tokens" else rate
            for rate in snapshot.rates
        ),
    )
    certified = estimate_chat_reservation(snapshot, input_tokens=1, request_params={"max_tokens": 1})
    assert certified.ceiling_usd == Decimal("0.00000226")
    extra = AttemptPriceRate(
        meter="search_calls", unit="request", unit_size=Decimal(1), unit_price=Decimal("0.01"), rate_entry_id="search"
    )
    with pytest.raises(AuthorityUnavailable):
        estimate_chat_reservation(
            replace(snapshot, rates=(*snapshot.rates, extra)), input_tokens=1000, request_params={"max_tokens": 100}
        )


@pytest.mark.parametrize("input_tokens", [None, 0, -1, True, 1.5, "100"])
def test_chat_estimate_rejects_missing_or_invalid_token_counts(input_tokens):
    from agentflow_core.budget.funder_authority import AuthorityUnavailable
    from agentflow_core.budget.request_price_ceiling import estimate_chat_reservation

    with pytest.raises(AuthorityUnavailable, match="positive input token estimate"):
        estimate_chat_reservation(
            captured_chat_price_snapshot(), input_tokens=input_tokens, request_params={"max_tokens": 100}
        )


@pytest.mark.parametrize("inputs,count", [("hello", 1), (["hello", "world"], 2), ([1, 2, 3], 1), ([[1, 2], [3]], 2)])
def test_embedding_bound_covers_each_input_at_model_context_capacity(inputs, count):
    from agentflow_core.llm.billing.request_price_ceiling import price_request_reservation

    snapshot = replace(
        captured_chat_price_snapshot(),
        operation="embedding",
        conservative=False,
        rates=tuple(rate for rate in captured_chat_price_snapshot().rates if rate.meter == "input_tokens"),
    )
    result = price_request_reservation(snapshot, context_window=8192, request_params={"input": inputs})
    assert result.ceiling_usd == Decimal("0.002048") * count
    assert result.conservative is True


def test_provider_batch_estimate_sums_each_item_at_its_own_input_tier():
    from agentflow_core.budget.request_price_ceiling import (
        estimate_chat_reservation,
        estimate_provider_batch_reservation,
    )

    long_input = AttemptPriceRate(
        meter="input_tokens",
        unit="token",
        unit_size=Decimal(1000000),
        unit_price=Decimal(3),
        rate_entry_id="long-input",
        dimensions={"long_context_tier": "above_200000_tokens"},
    )
    snapshot = replace(
        captured_chat_price_snapshot(), rates=(*captured_chat_price_snapshot().rates, long_input), conservative=False
    )

    batch = estimate_provider_batch_reservation(snapshot, item_input_tokens=[1000, 200001], output_tokens=1000)

    per_item = [
        estimate_chat_reservation(snapshot, input_tokens=tokens, request_params={"max_tokens": 1000}).ceiling_usd
        for tokens in (1000, 200001)
    ]
    assert per_item == [Decimal("0.00225"), Decimal("0.602003")]
    assert batch.ceiling_usd == sum(per_item)
    assert batch.conservative is False
    assert batch.rates == snapshot.rates


@pytest.mark.parametrize("item_input_tokens", [[], "1000", [1000, 0], [1000, None]])
def test_provider_batch_estimate_refuses_uncounted_items(item_input_tokens):
    from agentflow_core.budget.funder_authority import AuthorityUnavailable
    from agentflow_core.budget.request_price_ceiling import estimate_provider_batch_reservation

    with pytest.raises(AuthorityUnavailable):
        estimate_provider_batch_reservation(
            captured_chat_price_snapshot(), item_input_tokens=item_input_tokens, output_tokens=10
        )


def test_decision_admission_reserves_each_question_and_rejects_missing_prices():
    """A multi-question decision cannot enter the provider with a zero or single-head hold."""
    from agentflow_core.budget.funder_authority import AuthorityUnavailable
    from agentflow_core.llm.billing.attempt_price_snapshot import snapshot_provider_rate_card
    from agentflow_core.llm.billing.code_pricing import code_catalog_rate_card
    from agentflow_core.llm.billing.request_price_ceiling import price_request_reservation

    model = "openrouter/typesafe/jev-1.14"
    snapshot = snapshot_provider_rate_card(
        rate_card=code_catalog_rate_card(model=model, provider="openrouter", operation="decision"),
        model_name=model,
        operation="decision",
        request_dimensions={},
        ceiling_usd=Decimal(0),
        conservative=False,
    )
    questions = {"research": {"type": "noul"}, "urgency": {"type": "score"}}
    hold = price_request_reservation(snapshot, context_window=262144, request_params={"questions": questions})
    assert hold.ceiling_usd == Decimal("0.02202010")
    assert hold.conservative is True
    with pytest.raises(AuthorityUnavailable, match="captured input and output prices"):
        price_request_reservation(
            replace(snapshot, rates=tuple(rate for rate in snapshot.rates if rate.meter == "output_tokens")),
            context_window=262144,
            request_params={"questions": questions},
        )
    with pytest.raises(AuthorityUnavailable, match="bounded questions"):
        price_request_reservation(snapshot, context_window=262144, request_params={"questions": {}})
