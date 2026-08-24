"""Unit tests for the billing pricing module.

Pure-function tests against the canonical model registry — no mocks, no DB.
"""

from dataclasses import replace

import pytest

import framework.billing.pricing as pricing
from framework.billing.pricing import PRICING_VERSION, compute_cost
from framework.llm.model_registry import get_model_spec, get_supported_model_ids

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture
def estimated_rate_buckets(monkeypatch) -> list[str]:
    """Buckets the current test billed at a conservative substitute rate.

    ``billing.cache_rate_estimated`` is the only signal that a bucket was
    estimated; there is no field on the breakdown, because nothing consumed
    one. Every test that cares about the distinction reads this.
    """
    buckets: list[str] = []

    def _capture(_message, **kwargs) -> None:
        if kwargs.get("event") == "billing.cache_rate_estimated":
            buckets.append(str(kwargs["data"]["bucket"]))

    monkeypatch.setattr(pricing.logger, "warning", _capture)
    return buckets


# Collect canonical provider-qualified model IDs that have a rate table. That's
# everything the public model list should advertise as cost-trackable.
_MODELS_WITH_RATES = sorted(
    model_id
    for model_id in get_supported_model_ids()
    if (spec := get_model_spec(model_id)) is not None and spec.cost_per_1k_tokens is not None
)


def test_one_million_input_plus_one_million_output_sonnet_known_math():
    """1M input + 1M output at Sonnet rates ($3/$15 per 1M) == $18.00."""
    result = compute_cost(
        model_name="anthropic/claude-sonnet-4-5-20250929",
        input_tokens=1_000_000,
        output_tokens=1_000_000,
    )
    assert result["input_cost_usd"] == pytest.approx(3.0, abs=1e-10)
    assert result["output_cost_usd"] == pytest.approx(15.0, abs=1e-10)
    assert result["cached_cost_usd"] == pytest.approx(0.0, abs=1e-10)
    assert result["cache_write_cost_usd"] == pytest.approx(0.0, abs=1e-10)
    assert result["total_cost_usd"] == pytest.approx(18.0, abs=1e-10)


def test_cached_tokens_use_cached_rate_not_input_rate():
    """Cached-read tokens must bill at the cached rate, never the input rate.

    Opus-4-6: input=$5/1M, cached=$0.50/1M. 1M cached tokens -> $0.50,
    emphatically not $5.
    """
    result = compute_cost(
        model_name="anthropic/claude-opus-4-6",
        input_tokens=0,
        output_tokens=0,
        cached_tokens=1_000_000,
    )
    assert result["cached_cost_usd"] == pytest.approx(0.5, abs=1e-10)
    assert result["input_cost_usd"] == pytest.approx(0.0, abs=1e-10)
    assert result["total_cost_usd"] == pytest.approx(0.5, abs=1e-10)


def test_anthropic_one_hour_cache_write_uses_two_x_input_rate():
    result = compute_cost(
        model_name="anthropic/claude-sonnet-4-5-20250929",
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=1_000_000,
        cache_write_ttl="1h",
    )
    assert result["cache_write_cost_usd"] == pytest.approx(6.0, abs=1e-10)
    assert result["total_cost_usd"] == pytest.approx(6.0, abs=1e-10)
    assert result["pricing_basis"]["cache_write_ttl"] == "1h"
    assert result["pricing_basis"]["cache_write_rate_per_1k"] == pytest.approx(0.006, abs=1e-10)


def test_anthropic_one_hour_cache_write_flags_unpublished_bucket_as_estimated(monkeypatch, estimated_rate_buckets):
    """A published ``cache_write`` rate is what makes the 1-hour price exact.

    Without it the call already spent the tokens, so it bills the conservative
    2x-input ceiling — the same number the published path charges — but reports
    the bucket as estimated instead of claiming a published price.
    """
    spec = get_model_spec("anthropic/claude-sonnet-4-5-20250929")
    assert spec is not None
    rates = {**spec.cost_per_1k_tokens, "cache_write": None}
    monkeypatch.setattr(pricing, "get_model_spec", lambda _model_name: replace(spec, cost_per_1k_tokens=rates))

    result = compute_cost(
        model_name="anthropic/claude-sonnet-4-5-20250929",
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=1_000_000,
        cache_write_ttl="1h",
    )

    assert result["cache_write_cost_usd"] == pytest.approx(6.0, abs=1e-10)
    assert result["pricing_basis"]["cache_write_rate_per_1k"] == pytest.approx(0.006, abs=1e-10)
    assert estimated_rate_buckets == ["cache_write"]


def test_anthropic_one_hour_cache_write_on_published_bucket_is_not_estimated(estimated_rate_buckets):
    """The published path charges the identical rate without the estimated flag."""
    result = compute_cost(
        model_name="anthropic/claude-sonnet-4-5-20250929",
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=1_000_000,
        cache_write_ttl="1h",
    )

    assert result["pricing_basis"]["cache_write_rate_per_1k"] == pytest.approx(0.006, abs=1e-10)
    assert estimated_rate_buckets == []


def test_cache_write_rate_per_1k_reports_only_what_was_billed():
    """The basis field is the rate that priced this call, not a table lookup.

    A call with no cache-write tokens billed no cache-write rate, so reporting
    the model's published rate there would put an unapplied number in the
    audit trail next to a zero cost.
    """
    unbilled = compute_cost(
        model_name="anthropic/claude-sonnet-4-5-20250929",
        input_tokens=1_000,
        output_tokens=1_000,
    )
    billed = compute_cost(
        model_name="anthropic/claude-sonnet-4-5-20250929",
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=1_000,
    )

    assert unbilled["cache_write_cost_usd"] == pytest.approx(0.0, abs=1e-10)
    assert unbilled["pricing_basis"]["cache_write_rate_per_1k"] is None
    assert billed["pricing_basis"]["cache_write_rate_per_1k"] == pytest.approx(0.00375, abs=1e-10)


def test_published_zero_cached_rate_is_not_an_unpublished_bucket(monkeypatch):
    """``0.0`` is a rate; ``None`` is the absence of one. They must not merge."""
    spec = get_model_spec("anthropic/claude-sonnet-4-5-20250929")
    assert spec is not None
    rates = {**spec.cost_per_1k_tokens, "cached": 0.0}
    monkeypatch.setattr(pricing, "get_model_spec", lambda _model_name: replace(spec, cost_per_1k_tokens=rates))

    result = compute_cost(
        model_name="anthropic/claude-sonnet-4-5-20250929",
        input_tokens=0,
        output_tokens=0,
        cached_tokens=1_000_000,
    )

    assert result["cached_cost_usd"] == pytest.approx(0.0, abs=1e-10)


def test_gpt_55_standard_pricing_known_math():
    """GPT-5.5 standard tier: $5 input / $30 output / $0.50 cached per 1M."""
    result = compute_cost(
        model_name="openai/gpt-5.5",
        input_tokens=1_000,
        output_tokens=1_000,
        cached_tokens=1_000,
    )
    assert result["input_cost_usd"] == pytest.approx(0.005, abs=1e-10)
    assert result["output_cost_usd"] == pytest.approx(0.03, abs=1e-10)
    assert result["cached_cost_usd"] == pytest.approx(0.0005, abs=1e-10)
    assert result["total_cost_usd"] == pytest.approx(0.0355, abs=1e-10)


def test_gpt_55_long_context_pricing_threshold():
    """GPT-5.5 switches to the long-context tier above 272k billable input tokens."""
    result = compute_cost(
        model_name="openai/gpt-5.5",
        input_tokens=273_000,
        output_tokens=1_000,
    )
    assert result["input_cost_usd"] == pytest.approx(2.73, abs=1e-10)
    assert result["output_cost_usd"] == pytest.approx(0.045, abs=1e-10)
    assert result["total_cost_usd"] == pytest.approx(2.775, abs=1e-10)
    assert result["pricing_basis"]["rate_tier"] == "long_context"


def test_gpt_55_pro_pricing_known_math():
    """GPT-5.5 Pro: $30 input / $180 output per 1M."""
    result = compute_cost(
        model_name="openai/gpt-5.5-pro",
        input_tokens=1_000,
        output_tokens=1_000,
    )
    assert result["input_cost_usd"] == pytest.approx(0.03, abs=1e-10)
    assert result["output_cost_usd"] == pytest.approx(0.18, abs=1e-10)
    assert result["total_cost_usd"] == pytest.approx(0.21, abs=1e-10)


def test_unpublished_cached_reads_bill_at_the_full_input_rate(estimated_rate_buckets):
    """GPT-5.5 Pro publishes no cache-read discount, so reads bill as full input.

    The tokens are already spent by the time billing runs, so the call is priced
    at the strict ceiling (no discount) and flagged as estimated rather than
    failing the turn.
    """
    result = compute_cost(
        model_name="openai/gpt-5.5-pro",
        input_tokens=0,
        output_tokens=0,
        cached_tokens=100_000,
    )

    # $30/1M input, no cached rate -> 100k cached reads bill at the input rate.
    assert result["cached_cost_usd"] == pytest.approx(3.0, abs=1e-10)
    assert result["total_cost_usd"] == pytest.approx(3.0, abs=1e-10)
    assert estimated_rate_buckets == ["cached"]


def test_unpublished_cache_writes_bill_at_twice_the_input_rate(estimated_rate_buckets):
    """2x input is the priciest cache write any provider publishes (Anthropic 1h)."""
    result = compute_cost(
        model_name="openai/gpt-5.4",
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=100_000,
    )

    # $2.50/1M input (standard tier) -> 100k unpublished cache-write tokens bill at $0.50.
    assert result["pricing_basis"]["rate_tier"] == "standard"
    assert result["cache_write_cost_usd"] == pytest.approx(0.5, abs=1e-10)
    assert result["total_cost_usd"] == pytest.approx(0.5, abs=1e-10)
    assert estimated_rate_buckets == ["cache_write"]
    assert result["pricing_basis"]["cache_write_rate_per_1k"] == pytest.approx(0.005, abs=1e-10)


def test_unsupported_gemini_cache_writes_bill_at_the_conservative_ceiling(estimated_rate_buckets):
    """AgentFlow never creates Gemini cached-content resources, so a reported
    write counter is unexpected — it must overbill at 2x input, never raise
    post-spend and never bill below cost."""
    spec = get_model_spec("gemini/gemini-2.5-flash")
    assert spec is not None and spec.cost_per_1k_tokens.get("cache_write") is None
    input_rate = spec.cost_per_1k_tokens["input"]

    result = compute_cost(
        model_name="gemini/gemini-2.5-flash",
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=1_000,
    )

    assert estimated_rate_buckets == ["cache_write"]
    assert result["cache_write_cost_usd"] == pytest.approx(2 * input_rate, abs=1e-10)


def test_unpublished_cache_rate_estimate_is_logged_with_event_fields(monkeypatch):
    """The substitution must be loud — an estimated row is not a normal row."""
    warnings: list[dict[str, object]] = []
    monkeypatch.setattr(
        pricing.logger,
        "warning",
        lambda message, **kwargs: warnings.append({"message": str(message), **kwargs}),
    )

    compute_cost(model_name="openai/gpt-5.4", input_tokens=0, output_tokens=0, cache_write_tokens=1_000)

    assert [warning["event"] for warning in warnings] == ["billing.cache_rate_estimated"]
    assert warnings[0]["data"] == {
        "model": "openai/gpt-5.4",
        "bucket": "cache_write",
        "tokens": 1_000,
        "substitute_rate_per_1k": pytest.approx(0.005, abs=1e-10),
        "input_rate_per_1k": pytest.approx(0.0025, abs=1e-10),
        "input_rate_multiplier": 2.0,
    }


def test_zero_cache_tokens_never_estimate_a_rate(estimated_rate_buckets):
    """An unpublished bucket with no usage costs nothing and flags nothing."""
    result = compute_cost(
        model_name="openai/gpt-5.4",
        input_tokens=1_000,
        output_tokens=1_000,
        cache_write_tokens=0,
    )

    assert result["cache_write_cost_usd"] == 0.0
    assert estimated_rate_buckets == []


@pytest.mark.parametrize("bucket", ["input", "output"])
def test_missing_base_rates_still_fail_closed(bucket: str, monkeypatch):
    """input/output have no conservative ceiling, so an absent rate must raise."""
    spec = get_model_spec("openai/gpt-5.4")
    assert spec is not None
    rates = {**spec.cost_per_1k_tokens, bucket: None}
    monkeypatch.setattr(pricing, "get_model_spec", lambda _model_name: replace(spec, cost_per_1k_tokens=rates))

    with pytest.raises(KeyError, match=f"No published {bucket} pricing"):
        compute_cost(model_name="openai/gpt-5.4", input_tokens=1_000, output_tokens=1_000)


def test_gpt_55_pro_long_context_pricing_threshold():
    """GPT-5.5 Pro switches to the published long-context tier above 272k billable input tokens."""
    result = compute_cost(
        model_name="openai/gpt-5.5-pro",
        input_tokens=273_000,
        output_tokens=1_000,
    )
    assert result["input_cost_usd"] == pytest.approx(16.38, abs=1e-10)
    assert result["output_cost_usd"] == pytest.approx(0.27, abs=1e-10)
    assert result["total_cost_usd"] == pytest.approx(16.65, abs=1e-10)
    assert result["pricing_basis"]["rate_tier"] == "long_context"


def test_chat_latest_is_not_priced():
    with pytest.raises(KeyError, match="No pricing for model"):
        compute_cost(
            model_name="openai/chat-latest",
            input_tokens=1_000,
            output_tokens=1_000,
            cached_tokens=1_000,
        )


def test_gpt_54_long_context_pricing_threshold():
    """GPT-5.4 has the same 272k long-context threshold as GPT-5.5."""
    result = compute_cost(
        model_name="openai/gpt-5.4",
        input_tokens=273_000,
        output_tokens=1_000,
    )
    assert result["input_cost_usd"] == pytest.approx(1.365, abs=1e-10)
    assert result["output_cost_usd"] == pytest.approx(0.0225, abs=1e-10)
    assert result["total_cost_usd"] == pytest.approx(1.3875, abs=1e-10)


def test_gemini_35_flash_pricing_known_math():
    result = compute_cost(
        model_name="gemini/gemini-3.5-flash",
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cached_tokens=1_000_000,
    )
    assert result["input_cost_usd"] == pytest.approx(1.5, abs=1e-10)
    assert result["output_cost_usd"] == pytest.approx(9.0, abs=1e-10)
    assert result["cached_cost_usd"] == pytest.approx(0.15, abs=1e-10)
    assert result["total_cost_usd"] == pytest.approx(10.65, abs=1e-10)


def test_gemini_25_flash_cached_rate_uses_current_google_pricing():
    """Gemini 2.5 Flash cache reads are $0.03/M, not the old input/4 assumption."""
    result = compute_cost(
        model_name="gemini/gemini-2.5-flash",
        input_tokens=0,
        output_tokens=0,
        cached_tokens=1_000_000,
    )
    assert result["cached_cost_usd"] == pytest.approx(0.03, abs=1e-10)
    assert result["total_cost_usd"] == pytest.approx(0.03, abs=1e-10)


def test_gemini_25_pro_long_context_pricing_threshold():
    """Gemini 2.5 Pro switches tiers above 200k billable input tokens."""
    result = compute_cost(
        model_name="gemini/gemini-2.5-pro",
        input_tokens=201_000,
        output_tokens=1_000,
    )
    assert result["input_cost_usd"] == pytest.approx(0.5025, abs=1e-10)
    assert result["output_cost_usd"] == pytest.approx(0.015, abs=1e-10)
    assert result["total_cost_usd"] == pytest.approx(0.5175, abs=1e-10)


def test_cache_write_tokens_billed_at_anthropic_premium():
    """Anthropic cache writes bill at 1.25x input — collapsing to input would
    under-bill by 25% on the write portion (and collapsing to cached-read
    would under-bill by ~12x for Sonnet).
    """
    # Sonnet-4.5: input=$3/1M, cache_write=$3.75/1M. 1M cache-write tokens -> $3.75.
    result = compute_cost(
        model_name="anthropic/claude-sonnet-4-5-20250929",
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=1_000_000,
    )
    assert result["cache_write_cost_usd"] == pytest.approx(3.75, abs=1e-10)
    assert result["input_cost_usd"] == pytest.approx(0.0, abs=1e-10)
    assert result["cached_cost_usd"] == pytest.approx(0.0, abs=1e-10)
    assert result["total_cost_usd"] == pytest.approx(3.75, abs=1e-10)


def test_zero_tokens_returns_all_zero_no_division_error():
    """A no-op call (e.g. cached heartbeat) must not ZeroDivision or NaN."""
    result = compute_cost(
        model_name="anthropic/claude-haiku-4-5-20251001",
        input_tokens=0,
        output_tokens=0,
        cached_tokens=0,
        cache_write_tokens=0,
    )
    assert result["input_cost_usd"] == 0.0
    assert result["output_cost_usd"] == 0.0
    assert result["cached_cost_usd"] == 0.0
    assert result["cache_write_cost_usd"] == 0.0
    assert result["total_cost_usd"] == 0.0


def test_unknown_model_raises_key_error_does_not_silently_return_zero():
    """Engineering standard: fail loud on unknown model — never default to 0."""
    with pytest.raises(KeyError):
        compute_cost(
            model_name="does-not-exist-vnext",
            input_tokens=1000,
            output_tokens=1000,
        )


def test_bare_model_alias_resolves_via_registry():
    """``get_model_spec`` aliases ``claude-opus-4-6`` -> ``anthropic/...``.

    Callers should be able to pass either form; PR 3's LiteLLM instrumentation
    doesn't always get provider-prefixed names back.
    """
    full = compute_cost(model_name="anthropic/claude-opus-4-6", input_tokens=1000, output_tokens=1000)
    bare = compute_cost(model_name="claude-opus-4-6", input_tokens=1000, output_tokens=1000)
    assert full == bare


@pytest.mark.parametrize(
    "model_name",
    ["gpt-5.4-mini-2026-03-17", "openai/gpt-5.4-mini-2026-03-17"],
)
def test_openai_release_snapshot_alias_uses_canonical_pricing_basis(model_name: str):
    """Provider-returned OpenAI snapshot IDs share the canonical model pricing."""
    result = compute_cost(
        model_name=model_name,
        input_tokens=1000,
        output_tokens=1000,
        cached_tokens=1000,
    )

    assert result["input_cost_usd"] == pytest.approx(0.00075, abs=1e-10)
    assert result["output_cost_usd"] == pytest.approx(0.0045, abs=1e-10)
    assert result["cached_cost_usd"] == pytest.approx(0.000075, abs=1e-10)
    assert result["pricing_basis"]["model_name"] == "openai/gpt-5.4-mini"


def test_openai_release_snapshot_unknown_date_fails_closed():
    """Adjacent snapshot dates are not inferred from a priced canonical model."""
    with pytest.raises(KeyError, match="gpt-5.4-mini-2026-03-18"):
        compute_cost(
            model_name="gpt-5.4-mini-2026-03-18",
            input_tokens=1000,
            output_tokens=1000,
        )


@pytest.mark.parametrize("model_name", _MODELS_WITH_RATES)
def test_every_registered_model_computes_without_keyerror(model_name: str):
    """Every model with input/output rates computes when optional cache rates are published."""
    spec = get_model_spec(model_name)
    assert spec is not None and spec.cost_per_1k_tokens is not None
    rates = spec.cost_per_1k_tokens
    result = compute_cost(
        model_name=model_name,
        input_tokens=1000,
        output_tokens=1000,
        cached_tokens=100 if rates.get("cached") is not None else 0,
        cache_write_tokens=50 if rates.get("cache_write") is not None else 0,
    )
    assert result["pricing_version"] == PRICING_VERSION
    assert result["total_cost_usd"] >= 0.0


def test_anthropic_cache_write_reporting_routes_have_published_rates():
    reporting_models = [
        model_id
        for model_id in _MODELS_WITH_RATES
        if (spec := get_model_spec(model_id)) is not None
        and (
            spec.provider == "anthropic"
            or (spec.provider == "bedrock" and spec.supports_prompt_caching)
            or model_id.startswith("openrouter/anthropic/")
        )
    ]

    for model_id in reporting_models:
        compute_cost(
            model_name=model_id,
            input_tokens=0,
            output_tokens=0,
            cache_write_tokens=1,
        )


def test_pricing_version_is_stamped_on_every_return():
    """pricing_version is what makes rows re-auditable after rate changes."""
    result = compute_cost(
        model_name="openai/gpt-5.4-mini",
        input_tokens=500,
        output_tokens=200,
    )
    assert result["pricing_version"] == PRICING_VERSION
    assert isinstance(result["pricing_version"], str)
    assert result["pricing_version"]
    assert result["pricing_basis"]["pricing_version"] == PRICING_VERSION


def test_pricing_basis_records_default_service_tier_for_auditability():
    result = compute_cost(
        model_name="openai/gpt-5.4-mini",
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cached_tokens=1_000_000,
        service_tier="default",
    )
    assert result["input_cost_usd"] == pytest.approx(0.75, abs=1e-10)
    assert result["output_cost_usd"] == pytest.approx(4.5, abs=1e-10)
    assert result["cached_cost_usd"] == pytest.approx(0.075, abs=1e-10)
    assert result["total_cost_usd"] == pytest.approx(5.325, abs=1e-10)
    assert result["pricing_basis"]["service_tier"] == "default"
    assert result["pricing_basis"]["service_tier_pricing"] == "standard"
    assert result["pricing_basis"]["rate_tier"] == "standard"


def test_openai_unknown_service_tier_fails_closed():
    with pytest.raises(KeyError, match="service-tier pricing"):
        compute_cost(
            model_name="openai/gpt-5.4-mini",
            input_tokens=1_000,
            output_tokens=1_000,
            service_tier="mystery",
        )


@pytest.mark.parametrize(
    ("model_name", "service_tier"),
    [
        ("anthropic/claude-sonnet-4-20250514", "priority"),
        ("xai/grok-3", "batch"),
        ("openai/gpt-5.4-mini", "priority"),
        ("gemini/gemini-2.5-pro", "priority"),
        ("xai/grok-4.3", "priority"),
    ],
)
def test_unpublished_non_default_provider_service_tier_fails_closed(model_name: str, service_tier: str):
    with pytest.raises(KeyError, match="service-tier pricing"):
        compute_cost(
            model_name=model_name,
            input_tokens=1_000,
            output_tokens=1_000,
            service_tier=service_tier,
        )


def test_openai_flex_requires_catalog_pricing():
    with pytest.raises(KeyError, match="No published"):
        compute_cost(
            model_name="openai/gpt-5.4-mini",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            service_tier="flex",
        )


@pytest.mark.parametrize(
    ("model_name", "service_tier"),
    [
        ("openai/gpt-5.5-pro", "flex"),
        ("openai/gpt-5.5-pro", "batch"),
        ("openai/gpt-5.5", "priority"),
        ("openai/gpt-5.4", "priority"),
    ],
)
def test_openai_unpublished_long_context_service_tier_pricing_fails_closed(
    model_name: str,
    service_tier: str,
):
    with pytest.raises(KeyError, match="long-context pricing"):
        compute_cost(
            model_name=model_name,
            input_tokens=273_000,
            output_tokens=1_000,
            service_tier=service_tier,
        )


def test_openai_batch_rows_use_discounted_pricing_when_passed_to_pricer():
    result = compute_cost(
        model_name="openai/gpt-5.4-mini",
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        service_tier="batch",
    )
    assert result["input_cost_usd"] == pytest.approx(0.375, abs=1e-10)
    assert result["output_cost_usd"] == pytest.approx(2.25, abs=1e-10)
    assert result["total_cost_usd"] == pytest.approx(2.625, abs=1e-10)
    assert result["pricing_basis"]["service_tier"] == "batch"
    assert result["pricing_basis"]["service_tier_pricing"] == "provider_batch_discount"


def test_anthropic_batch_rows_use_discounted_pricing_when_passed_to_pricer():
    result = compute_cost(
        model_name="anthropic/claude-sonnet-4-20250514",
        input_tokens=1000,
        output_tokens=1000,
        service_tier="batch",
    )

    assert result["input_cost_usd"] == pytest.approx(0.0015, abs=1e-10)
    assert result["output_cost_usd"] == pytest.approx(0.0075, abs=1e-10)
    assert result["total_cost_usd"] == pytest.approx(0.009, abs=1e-10)
    assert result["pricing_basis"]["service_tier"] == "batch"
    assert result["pricing_basis"]["service_tier_pricing"] == "provider_batch_discount"


def test_gemini_batch_rows_use_discounted_pricing_when_passed_to_pricer():
    standard = compute_cost(
        model_name="gemini/gemini-2.5-flash",
        input_tokens=1000,
        output_tokens=1000,
    )
    batch = compute_cost(
        model_name="gemini/gemini-2.5-flash",
        input_tokens=1000,
        output_tokens=1000,
        service_tier="batch",
    )

    assert batch["input_cost_usd"] == pytest.approx(standard["input_cost_usd"] * 0.5, abs=1e-10)
    assert batch["output_cost_usd"] == pytest.approx(standard["output_cost_usd"] * 0.5, abs=1e-10)
    assert batch["total_cost_usd"] == pytest.approx(standard["total_cost_usd"] * 0.5, abs=1e-10)
    assert batch["pricing_basis"]["service_tier"] == "batch"
    assert batch["pricing_basis"]["service_tier_pricing"] == "provider_batch_discount"


def test_total_equals_sum_of_components():
    """Arithmetic invariant: total == input + output + cached + cache_write."""
    result = compute_cost(
        model_name="anthropic/claude-sonnet-4-5-20250929",
        input_tokens=123_456,
        output_tokens=78_910,
        cached_tokens=11_000,
        cache_write_tokens=5_000,
    )
    components_sum = (
        result["input_cost_usd"]
        + result["output_cost_usd"]
        + result["cached_cost_usd"]
        + result["cache_write_cost_usd"]
    )
    assert result["total_cost_usd"] == pytest.approx(components_sum, abs=1e-12)
