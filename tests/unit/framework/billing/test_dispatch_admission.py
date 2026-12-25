"""Characterization tests for provider dispatch admission pricing helpers."""

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from agentflow_core.budget.funder_authority import AuthorityUnavailable
from agentflow_core.budget.provider_dispatch_attempt import ProviderDispatchAttempt
from agentflow_core.llm.billing import dispatch_admission
from agentflow_core.llm.billing.errors import LLMUsageAccountingError
from agentflow_core.llm.billing.provider_charge_plan import capture_provider_charge_plan
from agentflow_core.llm.billing.provider_usage_recording import record_raw_embedding_usage
from tests.fixtures.llm_usage_finalization import capture_dispatch_finalization
from tests.fixtures.provider_prices import captured_chat_price_snapshot

MODEL = "openai/gpt-5.4-mini"


async def test_openrouter_embedding_reserves_each_input_without_replacing_receipt_settlement(monkeypatch):
    model = "openrouter/openai/text-embedding-3-small"
    plan = await capture_provider_charge_plan(
        model=model,
        operation="embedding",
        credentials=SimpleNamespace(billing_scope_id="scope", credential_version_id="version"),
        effective_at=datetime.now(timezone.utc),
    )
    snapshot = dispatch_admission._capture_attempt_price_snapshot(
        charge_plan=plan, price_snapshot=None, model=model, canonical_model=model
    )
    _, _, ceiling = await dispatch_admission._price_dispatch_reservation(
        operation="embedding",
        price_snapshot=snapshot,
        request_params={"input": ["first chunk", "second chunk"]},
        canonical_model=model,
    )
    # Two 8191-token windows at $0.02 per million input tokens.
    assert ceiling == "0.00032764"
    assert plan.rate_card is None

    # OpenRouter returns the bare OpenAI model ID in the embedding response.
    attempt = ProviderDispatchAttempt("attempt", "tenant", "event", snapshot)
    finalized = capture_dispatch_finalization(monkeypatch)

    async def settle(served_model):
        await record_raw_embedding_usage(
            tenant_id="tenant",
            context=None,
            model=model,
            response=SimpleNamespace(model=served_model, usage={"prompt_tokens": 5, "cost": Decimal("1e-7")}),
            duration_ms=10,
            usage_event_key="event",
            provider_dispatch_attempt=attempt,
            charge_plan=plan,
        )

    await settle("text-embedding-3-small")
    payload = finalized[0].payload
    assert payload["model_name"] == model
    assert payload["served_model_name"] == "text-embedding-3-small"
    assert Decimal(payload["total_cost_usd"]) == Decimal("1e-7")
    with pytest.raises(ValueError, match="price snapshot model_name"):
        await settle("text-embedding-3-large")
    assert len(finalized) == 1


def _plan(**overrides):
    values = {
        "provider": "openai",
        "operation": "chat_completion",
        "effective_at": datetime(2026, 9, 1, tzinfo=timezone.utc),
        "request_dimensions": {"service_tier": "default", "routing_mode": "direct"},
        "rate_card": None,
        "pricing_authority": "provider_rate_card",
        "extension_pricing_digest": None,
        "requires_price_snapshot": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _rate_card(snapshot):
    return SimpleNamespace(
        rate_card_id=snapshot.source_reference,
        digest=snapshot.source_digest,
        source_version=snapshot.source_version,
        effective_from=snapshot.source_effective_at,
    )


def test_captured_snapshot_matching_identity_is_returned(monkeypatch):
    monkeypatch.setattr(dispatch_admission, "requires_exact_provider_cost_receipt", lambda _model: False)
    snapshot = captured_chat_price_snapshot()

    captured = dispatch_admission._capture_attempt_price_snapshot(
        charge_plan=_plan(), price_snapshot=snapshot, model=MODEL, canonical_model=MODEL
    )

    assert captured is snapshot


def test_snapshot_identity_mismatch_is_refused(monkeypatch):
    monkeypatch.setattr(dispatch_admission, "requires_exact_provider_cost_receipt", lambda _model: False)
    with pytest.raises(LLMUsageAccountingError, match="identity does not match"):
        dispatch_admission._capture_attempt_price_snapshot(
            charge_plan=_plan(provider="anthropic"),
            price_snapshot=captured_chat_price_snapshot(),
            model=MODEL,
            canonical_model=MODEL,
        )


def test_missing_prices_are_refused(monkeypatch):
    monkeypatch.setattr(dispatch_admission, "requires_exact_provider_cost_receipt", lambda _model: False)
    with pytest.raises(LLMUsageAccountingError, match="requires captured reservation prices"):
        dispatch_admission._capture_attempt_price_snapshot(
            charge_plan=_plan(), price_snapshot=None, model=MODEL, canonical_model=MODEL
        )


def test_plan_rate_card_is_snapshotted_when_no_snapshot_was_captured(monkeypatch):
    snapshot = captured_chat_price_snapshot()
    calls = []

    def fake_snapshot(**kwargs):
        calls.append(kwargs)
        return snapshot

    monkeypatch.setattr(dispatch_admission, "requires_exact_provider_cost_receipt", lambda _model: False)
    monkeypatch.setattr(dispatch_admission, "snapshot_provider_rate_card", fake_snapshot)
    plan = _plan(rate_card=_rate_card(snapshot))

    captured = dispatch_admission._capture_attempt_price_snapshot(
        charge_plan=plan, price_snapshot=None, model=MODEL, canonical_model=MODEL
    )

    assert captured is snapshot
    assert len(calls) == 1
    assert calls[0]["rate_card"] is plan.rate_card
    assert "preserve_exact_bedrock_model" not in calls[0]


def test_required_snapshot_without_rate_card_is_refused():
    with pytest.raises(LLMUsageAccountingError, match="requires a captured rate schedule"):
        dispatch_admission._capture_attempt_price_snapshot(
            charge_plan=_plan(requires_price_snapshot=True),
            price_snapshot=captured_chat_price_snapshot(),
            model=MODEL,
            canonical_model=MODEL,
        )


def test_required_snapshot_must_match_plan_rate_card():
    snapshot = captured_chat_price_snapshot()
    plan = _plan(requires_price_snapshot=True, rate_card=_rate_card(replace(snapshot, source_digest="c" * 64)))
    with pytest.raises(LLMUsageAccountingError, match="does not match the captured charge plan"):
        dispatch_admission._capture_attempt_price_snapshot(
            charge_plan=plan, price_snapshot=snapshot, model=MODEL, canonical_model=MODEL
        )


def test_extension_priced_snapshot_must_carry_extension_provenance():
    snapshot = captured_chat_price_snapshot()
    plan = _plan(
        requires_price_snapshot=True,
        rate_card=_rate_card(snapshot),
        pricing_authority="extension_model_spec",
        extension_pricing_digest="d" * 64,
    )
    with pytest.raises(LLMUsageAccountingError, match="extension pricing provenance"):
        dispatch_admission._capture_attempt_price_snapshot(
            charge_plan=plan, price_snapshot=snapshot, model=MODEL, canonical_model=MODEL
        )


@pytest.mark.parametrize(
    "items",
    [None, [], [[]], [[{"role": "user", "content": "hi"}], "not-a-list"], [["not-a-message"]]],
)
async def test_batch_reservation_requires_every_items_messages(items):
    with pytest.raises(AuthorityUnavailable, match="requires every item's assembled messages"):
        await dispatch_admission._price_dispatch_reservation(
            operation=dispatch_admission.PROVIDER_BATCH_DISPATCH_OPERATION,
            price_snapshot=captured_chat_price_snapshot(),
            request_params={"items": items},
            canonical_model=MODEL,
        )


@pytest.mark.parametrize("messages", [None, [], ["not-a-message"]])
async def test_chat_reservation_requires_assembled_messages(messages):
    with pytest.raises(AuthorityUnavailable, match="requires the assembled request messages"):
        await dispatch_admission._price_dispatch_reservation(
            operation="chat_completion",
            price_snapshot=captured_chat_price_snapshot(),
            request_params={"messages": messages},
            canonical_model=MODEL,
        )


async def test_chat_reservation_token_count_failure_is_authority_unavailable(monkeypatch):
    def failing_count(**kwargs):
        raise RuntimeError("tokenizer down")

    monkeypatch.setattr(dispatch_admission, "count_local_tokens", failing_count)
    with pytest.raises(AuthorityUnavailable, match="could not estimate request input tokens"):
        await dispatch_admission._price_dispatch_reservation(
            operation="chat_completion",
            price_snapshot=captured_chat_price_snapshot(),
            request_params={"messages": [{"role": "user", "content": "hi"}]},
            canonical_model=MODEL,
        )


async def test_chat_reservation_reprices_with_counted_input_tokens(monkeypatch):
    repriced = captured_chat_price_snapshot(ceiling="0.5")
    seen = {}

    def fake_count(**kwargs):
        seen["count"] = kwargs
        return 42

    def fake_reprice(snapshot, *, context_window, request_params, input_tokens):
        seen["reprice"] = {"context_window": context_window, "input_tokens": input_tokens}
        return repriced

    monkeypatch.setattr(dispatch_admission, "count_local_tokens", fake_count)
    monkeypatch.setattr(dispatch_admission, "price_request_reservation", fake_reprice)
    monkeypatch.setattr(dispatch_admission, "get_model_context_window", lambda _model: 1000)
    params = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 7, "tools": ["t"], "tool_choice": "auto"}

    snapshot, estimate, ceiling = await dispatch_admission._price_dispatch_reservation(
        operation="chat_completion",
        price_snapshot=captured_chat_price_snapshot(),
        request_params=params,
        canonical_model=MODEL,
    )

    assert snapshot is repriced
    assert estimate == {"input_tokens": 42, "output_tokens": 7}
    assert ceiling == "0.5"
    assert seen["count"]["tools"] == ["t"]
    assert seen["count"]["tool_choice"] == "auto"
    assert seen["count"]["default_image_estimate"] is True
    assert seen["reprice"] == {"context_window": 1000, "input_tokens": 42}


async def test_batch_reservation_sums_items_without_request_repricing(monkeypatch):
    batched = captured_chat_price_snapshot(ceiling="1.5")
    monkeypatch.setattr(dispatch_admission, "count_local_tokens", lambda **kwargs: len(kwargs["messages"]))
    monkeypatch.setattr(
        dispatch_admission,
        "estimate_provider_batch_reservation",
        lambda _snapshot, **_kwargs: batched,
    )

    def unexpected_reprice(*args, **kwargs):
        raise AssertionError("batch admission must not reprice as a single request")

    monkeypatch.setattr(dispatch_admission, "price_request_reservation", unexpected_reprice)
    message = {"role": "user", "content": "hi"}

    snapshot, estimate, ceiling = await dispatch_admission._price_dispatch_reservation(
        operation=dispatch_admission.PROVIDER_BATCH_DISPATCH_OPERATION,
        price_snapshot=captured_chat_price_snapshot(),
        request_params={"items": [[message], [message, message]], "max_tokens": 9},
        canonical_model=MODEL,
    )

    assert snapshot is batched
    assert estimate == {"item_input_tokens": [1, 2], "output_tokens": 9}
    assert ceiling == "1.5"
