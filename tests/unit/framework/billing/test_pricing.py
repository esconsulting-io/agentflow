"""Unit tests for the billing pricing module.

Pure-function tests against the canonical model registry — no mocks, no DB.
"""

from dataclasses import replace
from decimal import Decimal

import pytest

import framework.billing.pricing as pricing
from framework.billing.pricing import PRICING_VERSION, compute_cost
from framework.llm.model_registry import get_model_spec

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize(
    ("model", "tier", "input_cost", "cached_cost", "output_cost"),
    [
        ("openai/gpt-6-astra", "default", "0.01", "0.001", "0.05"),
        ("openai/gpt-6.1-sol", "default", "0.002", "0.0001", "0.01"),
        ("openai/gpt-6-luna", "default", "0.0001", "0.00001", "0.0005"),
        ("anthropic/claude-fable-5-1", "default", "0.01", "0.00025", "0.05"),
        ("openai/gpt-6.2-astra", "default", "0.008", "0.0004", "0.04"),
        ("openai/gpt-6.2-astra", "batch", "0.004", "0.0002", "0.02"),
        ("openai/gpt-6.2-sol", "default", "0.002", "0.0001", "0.01"),
        ("openai/gpt-6.1-terra", "default", "0.001", "0.00005", "0.005"),
        ("openai/gpt-6.1-terra", "flex", "0.0005", "0.000025", "0.0025"),
        ("anthropic/claude-fable-5-2", "default", "0.008", "0.0002", "0.04"),
        ("anthropic/claude-fable-5-2", "batch", "0.004", "0.0001", "0.02"),
        ("anthropic/claude-opus-5-5", "default", "0.004", "0.0002", "0.02"),
        ("anthropic/claude-sonnet-5-5", "default", "0.002", "0.0001", "0.01"),
        ("anthropic/claude-sonnet-5-5", "batch", "0.001", "0.00005", "0.005"),
        ("anthropic/claude-haiku-5-5", "default", "0.0001", "0.00001", "0.0005"),
        ("gemini/gemini-3.8-flash", "default", "0.00075", "0.000075", "0.00375"),
        ("gemini/gemini-3.8-flash", "batch", "0.000375", "0.0000375", "0.001875"),
        ("gemini/gemini-3.8-flash", "flex", "0.000375", "0.0000375", "0.001875"),
        ("gemini/gemini-3.8-flash", "priority", "0.00135", "0.000135", "0.00675"),
        ("gemini/gemini-3.5-flash-lite", "default", "0.0003", "0.00003", "0.0025"),
        ("gemini/gemini-3.5-flash-lite", "batch", "0.00015", "0.00002", "0.00125"),
        ("gemini/gemini-3.5-flash-lite", "flex", "0.00015", "0.00002", "0.00125"),
        ("gemini/gemini-3.5-flash-lite", "priority", "0.00054", "0.00005", "0.0045"),
        ("gemini/gemini-3.1-pro-preview", "batch", "0.001", "0.0002", "0.006"),
        ("gemini/gemini-3.1-flash-lite", "batch", "0.000125", "0.0000125", "0.00075"),
        ("gemini/gemini-3-flash-preview", "batch", "0.00025", "0.00005", "0.0015"),
        ("gemini/gemini-2.5-pro", "batch", "0.000625", "0.000125", "0.005"),
        ("gemini/gemini-2.5-flash", "batch", "0.00015", "0.00003", "0.00125"),
        ("gemini/gemini-2.5-flash-lite", "batch", "0.00005", "0.00001", "0.0002"),
        ("xai/grok-4.7", "default", "0.002", "0.0005", "0.006"),
        ("xai/grok-4.7", "batch", "0.0016", "0.0004", "0.0048"),
    ],
)
def test_current_model_usage_charges_match_published_prices(model, tier, input_cost, cached_cost, output_cost):
    """Charge each usage bucket at reviewed provider prices, including rounded Google cache rates."""
    result = compute_cost(
        model_name=model, input_tokens=1000, cached_tokens=1000, output_tokens=1000, service_tier=tier
    )
    assert result["input_cost_usd"] == Decimal(input_cost)
    assert result["cached_cost_usd"] == Decimal(cached_cost)
    assert result["output_cost_usd"] == Decimal(output_cost)
    assert result["total_cost_usd"] == Decimal(input_cost) + Decimal(cached_cost) + Decimal(output_cost)


@pytest.mark.parametrize(
    ("model", "input_tokens", "cached_tokens", "tier", "expected_total"),
    [
        ("openai/gpt-6.1-sol", 272000, 0, "default", "0.554"),
        ("openai/gpt-6.1-sol", 272001, 0, "default", "1.103004"),
        ("openai/gpt-6.1-sol", 272001, 0, "flex", "0.551502"),
        ("openai/gpt-6.1-sol", 272001, 0, "batch", "0.551502"),
        ("openai/gpt-6.2-astra", 272000, 0, "default", "2.216"),
        ("openai/gpt-6.2-astra", 272001, 0, "default", "4.412016"),
        ("openai/gpt-6.2-astra", 272001, 0, "batch", "2.206008"),
        ("openai/gpt-6.1-terra", 272001, 0, "flex", "0.275751"),
        ("anthropic/claude-haiku-5-5", 100000, 0, "default", "0.0105"),
        ("anthropic/claude-haiku-5-5", 100001, 0, "default", "0.0525005"),
        ("xai/grok-4.7", 199999, 0, "default", "0.405998"),
        ("xai/grok-4.7", 200000, 0, "default", "0.812"),
        ("xai/grok-4.7", 199999, 0, "batch", "0.3247984"),
        ("xai/grok-4.7", 200000, 0, "batch", "0.6496"),
        ("gemini/gemini-3.1-pro-preview", 199000, 1000, "batch", "0.2052"),
        ("gemini/gemini-3.1-pro-preview", 199001, 1000, "batch", "0.407402"),
        ("gemini/gemini-2.5-pro", 199000, 1000, "batch", "0.1295"),
        ("gemini/gemini-2.5-pro", 199001, 1000, "batch", "0.25650125"),
    ],
)
def test_current_model_request_prices_honor_context_boundaries(
    model, input_tokens, cached_tokens, tier, expected_total
):
    """New releases must charge the full request at the published context/tier rates."""
    result = compute_cost(
        model_name=model,
        input_tokens=input_tokens,
        cached_tokens=cached_tokens,
        output_tokens=1000,
        service_tier=tier,
    )
    assert result["total_cost_usd"] == Decimal(expected_total)


@pytest.mark.parametrize(
    ("model", "tokens", "ttl", "expected_total"),
    [
        ("openai/gpt-6.1-sol", 1000, None, "0.0025"),
        ("openai/gpt-6.2-astra", 1000, None, "0.01"),
        ("anthropic/claude-fable-5-2", 1000, "1h", "0.016"),
        ("anthropic/claude-haiku-5-5", 100000, "1h", "0.02"),
        ("anthropic/claude-haiku-5-5", 100001, "1h", "0.100001"),
    ],
)
def test_current_model_cache_writes_use_published_rates(model, tokens, ttl, expected_total):
    result = compute_cost(
        model_name=model, input_tokens=0, output_tokens=0, cache_write_tokens=tokens, cache_write_ttl=ttl
    )
    assert result["total_cost_usd"] == Decimal(expected_total)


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


def test_one_million_input_plus_one_million_output_sonnet_known_math():
    """1M input + 1M output at Sonnet rates ($3/$15 per 1M) == $18.00."""
    result = compute_cost(
        model_name="anthropic/claude-sonnet-4-5-20250929",
        input_tokens=1_000_000,
        output_tokens=1_000_000,
    )
    assert result["input_cost_usd"] == Decimal("3.0")
    assert result["output_cost_usd"] == Decimal("15.0")
    assert result["cached_cost_usd"] == Decimal("0")
    assert result["cache_write_cost_usd"] == Decimal("0")
    assert result["total_cost_usd"] == Decimal("18.0")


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
    assert result["cached_cost_usd"] == Decimal("0.5")
    assert result["input_cost_usd"] == Decimal("0")
    assert result["total_cost_usd"] == Decimal("0.5")


def test_anthropic_one_hour_cache_write_uses_two_x_input_rate():
    result = compute_cost(
        model_name="anthropic/claude-sonnet-4-5-20250929",
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=1_000_000,
        cache_write_ttl="1h",
    )
    assert result["cache_write_cost_usd"] == Decimal("6.0")
    assert result["total_cost_usd"] == Decimal("6.0")
    assert result["pricing_basis"]["cache_write_ttl"] == "1h"
    assert result["pricing_basis"]["cache_write_rate_per_1k"] == "0.006"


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

    assert result["cache_write_cost_usd"] == Decimal("6")
    assert result["pricing_basis"]["cache_write_rate_per_1k"] == "0.006"
    assert estimated_rate_buckets == ["cache_write"]
    assert result["execution_charge"].source == "estimated_ceiling"


def test_anthropic_one_hour_cache_write_on_published_bucket_is_not_estimated(estimated_rate_buckets):
    """The published path charges the identical rate without the estimated flag."""
    result = compute_cost(
        model_name="anthropic/claude-sonnet-4-5-20250929",
        input_tokens=0,
        output_tokens=0,
        cache_write_tokens=1_000_000,
        cache_write_ttl="1h",
    )

    assert result["pricing_basis"]["cache_write_rate_per_1k"] == "0.006"
    assert estimated_rate_buckets == []
    # Identical number, but this one is a published price, so it settles as one.
    assert result["execution_charge"].source == "rate_card"
    assert result["pricing_basis"]["cost_source"] == "published_rate"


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

    assert unbilled["cache_write_cost_usd"] == Decimal(0)
    assert unbilled["pricing_basis"]["cache_write_rate_per_1k"] is None
    assert billed["pricing_basis"]["cache_write_rate_per_1k"] == "0.00375"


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
    assert result["input_cost_usd"] == Decimal("0.005")
    assert result["output_cost_usd"] == Decimal("0.03")
    assert result["cached_cost_usd"] == Decimal("0.0005")
    assert result["total_cost_usd"] == Decimal("0.0355")


def test_gpt_55_long_context_pricing_threshold():
    """GPT-5.5 switches to the long-context tier above 272k billable input tokens."""
    result = compute_cost(
        model_name="openai/gpt-5.5",
        input_tokens=273_000,
        output_tokens=1_000,
    )
    assert result["input_cost_usd"] == Decimal("2.73")
    assert result["output_cost_usd"] == Decimal("0.045")
    assert result["total_cost_usd"] == Decimal("2.775")
    assert result["pricing_basis"]["rate_tier"] == "long_context"


def test_gpt_55_pro_pricing_known_math():
    """GPT-5.5 Pro: $30 input / $180 output per 1M."""
    result = compute_cost(
        model_name="openai/gpt-5.5-pro",
        input_tokens=1_000,
        output_tokens=1_000,
    )
    assert result["input_cost_usd"] == Decimal("0.03")
    assert result["output_cost_usd"] == Decimal("0.18")
    assert result["total_cost_usd"] == Decimal("0.21")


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
    assert result["cached_cost_usd"] == Decimal("3")
    assert result["total_cost_usd"] == Decimal("3")
    assert estimated_rate_buckets == ["cached"]
    # A bound is not a price: the charge says so, and so does the basis.
    assert result["execution_charge"].source == "estimated_ceiling"
    assert result["pricing_basis"]["cost_source"] == "estimated_ceiling"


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
    assert result["cache_write_cost_usd"] == Decimal("0.5")
    assert result["total_cost_usd"] == Decimal("0.5")
    assert estimated_rate_buckets == ["cache_write"]
    assert result["pricing_basis"]["cache_write_rate_per_1k"] == "0.005"
    assert result["execution_charge"].source == "estimated_ceiling"
    # The rate table keeps the unpublished bucket visible as ``None``; the
    # billed rate above is the ceiling, not something the table now claims.
    assert result["pricing_basis"]["rate_card_per_1k_usd"]["cache_write"] is None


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
    assert result["cache_write_cost_usd"] == 2 * input_rate
    assert result["execution_charge"].source == "estimated_ceiling"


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
        "substitute_rate_per_1k": "0.005",
        "input_rate_per_1k": "0.0025",
        "input_rate_multiplier": "2",
    }


def test_zero_cache_tokens_never_estimate_a_rate(estimated_rate_buckets):
    """An unpublished bucket with no usage costs nothing and flags nothing."""
    result = compute_cost(
        model_name="openai/gpt-5.4",
        input_tokens=1_000,
        output_tokens=1_000,
        cache_write_tokens=0,
    )

    assert result["cache_write_cost_usd"] == Decimal(0)
    assert estimated_rate_buckets == []
    # Nothing was estimated, so the charge stays an exact rate-card charge even
    # though the model's cache-write bucket is unpublished.
    assert result["execution_charge"].source == "rate_card"
    assert result["pricing_basis"]["cost_source"] == "published_rate"


@pytest.mark.parametrize("bucket", ["input", "output"])
def test_missing_base_rates_still_fail_closed(bucket: str, monkeypatch):
    """input/output have no conservative ceiling, so an absent rate must raise."""
    spec = get_model_spec("openai/gpt-5.4")
    assert spec is not None
    rates = {**spec.cost_per_1k_tokens, bucket: None}
    monkeypatch.setattr(pricing, "get_model_spec", lambda _model_name: replace(spec, cost_per_1k_tokens=rates))

    with pytest.raises(KeyError, match=f"No published {bucket} pricing"):
        compute_cost(model_name="openai/gpt-5.4", input_tokens=1_000, output_tokens=1_000)


def test_gpt_55_pro_uses_published_long_context_surcharge():
    result = compute_cost(
        model_name="openai/gpt-5.5-pro",
        input_tokens=273_000,
        output_tokens=1_000,
    )
    assert result["input_cost_usd"] == Decimal("16.38")
    assert result["output_cost_usd"] == Decimal("0.27")
    assert result["total_cost_usd"] == Decimal("16.65")
    assert result["pricing_basis"]["rate_tier"] == "long_context"


def test_unpublished_cached_reads_hit_the_ceiling_on_the_long_context_tier(estimated_rate_buckets):
    """The ceiling follows the tier: no long-context cached rate, so full long-context input.

    GPT-5.5 Pro publishes no cache-read discount at either tier. The estimate
    must be taken against the rates that actually priced the call -- $60/M
    long-context input here, not the $30/M standard rate -- or the substitute
    would understate the spend on exactly the calls that cost the most.
    """
    result = compute_cost(
        model_name="openai/gpt-5.5-pro",
        input_tokens=200_001,
        output_tokens=0,
        cached_tokens=72_000,
    )

    assert result["pricing_basis"]["rate_tier"] == "long_context"
    assert result["cached_cost_usd"] == Decimal("4.32")
    assert estimated_rate_buckets == ["cached"]
    assert result["execution_charge"].source == "estimated_ceiling"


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
    assert result["input_cost_usd"] == Decimal("1.365")
    assert result["output_cost_usd"] == Decimal("0.0225")
    assert result["total_cost_usd"] == Decimal("1.3875")


def test_gemini_35_flash_pricing_known_math():
    result = compute_cost(
        model_name="gemini/gemini-3.5-flash",
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cached_tokens=1_000_000,
    )
    assert result["input_cost_usd"] == Decimal("1.5")
    assert result["output_cost_usd"] == Decimal("9.0")
    assert result["cached_cost_usd"] == Decimal("0.15")
    assert result["total_cost_usd"] == Decimal("10.65")


def test_gemini_25_flash_cached_rate_uses_current_google_pricing():
    """Gemini 2.5 Flash cache reads are $0.03/M, not the old input/4 assumption."""
    result = compute_cost(
        model_name="gemini/gemini-2.5-flash",
        input_tokens=0,
        output_tokens=0,
        cached_tokens=1_000_000,
    )
    assert result["cached_cost_usd"] == Decimal("0.03")
    assert result["total_cost_usd"] == Decimal("0.03")


def test_gemini_25_pro_long_context_pricing_threshold():
    """Gemini 2.5 Pro switches tiers above 200k billable input tokens."""
    result = compute_cost(
        model_name="gemini/gemini-2.5-pro",
        input_tokens=201_000,
        output_tokens=1_000,
    )
    assert result["input_cost_usd"] == Decimal("0.5025")
    assert result["output_cost_usd"] == Decimal("0.015")
    assert result["total_cost_usd"] == Decimal("0.5175")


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
    assert result["cache_write_cost_usd"] == Decimal("3.75")
    assert result["input_cost_usd"] == Decimal("0")
    assert result["cached_cost_usd"] == Decimal("0")
    assert result["total_cost_usd"] == Decimal("3.75")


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

    assert result["input_cost_usd"] == Decimal("0.00075")
    assert result["output_cost_usd"] == Decimal("0.0045")
    assert result["cached_cost_usd"] == Decimal("0.000075")
    assert result["pricing_basis"]["model_name"] == "openai/gpt-5.4-mini"


def test_openai_release_snapshot_unknown_date_fails_closed():
    """Adjacent snapshot dates are not inferred from a priced canonical model."""
    with pytest.raises(KeyError, match="gpt-5.4-mini-2026-03-18"):
        compute_cost(
            model_name="gpt-5.4-mini-2026-03-18",
            input_tokens=1000,
            output_tokens=1000,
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
    assert result["input_cost_usd"] == Decimal("0.75")
    assert result["output_cost_usd"] == Decimal("4.5")
    assert result["cached_cost_usd"] == Decimal("0.075")
    assert result["total_cost_usd"] == Decimal("5.325")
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
        ("anthropic/claude-sonnet-4-6", "priority"),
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
    assert result["input_cost_usd"] == Decimal("0.375")
    assert result["output_cost_usd"] == Decimal("2.25")
    assert result["total_cost_usd"] == Decimal("2.625")
    assert result["pricing_basis"]["service_tier"] == "batch"
    assert result["pricing_basis"]["service_tier_pricing"] == "provider_batch_discount"


def test_gpt_55_pro_batch_uses_discounted_published_long_context_rates():
    result = compute_cost(
        model_name="openai/gpt-5.5-pro",
        input_tokens=273_000,
        output_tokens=1_000,
        service_tier="batch",
    )

    assert result["input_cost_usd"] == Decimal("8.19")
    assert result["output_cost_usd"] == Decimal("0.135")
    assert result["total_cost_usd"] == Decimal("8.325")
    assert result["pricing_basis"]["rate_tier"] == "long_context"
    assert result["pricing_basis"]["service_tier_pricing"] == "provider_batch_discount"


def test_anthropic_batch_rows_use_discounted_pricing_when_passed_to_pricer():
    result = compute_cost(
        model_name="anthropic/claude-sonnet-4-6",
        input_tokens=1000,
        output_tokens=1000,
        service_tier="batch",
    )

    assert result["input_cost_usd"] == Decimal("0.0015")
    assert result["output_cost_usd"] == Decimal("0.0075")
    assert result["total_cost_usd"] == Decimal("0.009")
    assert result["pricing_basis"]["service_tier"] == "batch"
    assert result["pricing_basis"]["service_tier_pricing"] == "provider_batch_discount"


def test_compute_cost_returns_factual_rate_card_lines() -> None:
    """Fails when token-rate spend is not represented by exact, auditable billable lines."""
    result = compute_cost(
        model_name="anthropic/claude-sonnet-4-5-20250929",
        input_tokens=1_000,
        output_tokens=2_000,
        cached_tokens=3_000,
        cache_write_tokens=4_000,
        cache_write_ttl="1h",
    )

    charge = result["execution_charge"]
    assert charge.source == "rate_card"
    assert charge.source_reference == result["pricing_version"]
    assert charge.currency == "USD"
    assert charge.total == result["total_cost_usd"]
    actual_lines = [
        (line.meter, line.quantity, line.unit, line.unit_size, line.unit_price, line.amount) for line in charge.lines
    ]
    assert actual_lines == [
        ("input_tokens", Decimal("1000"), "token", Decimal("1000"), Decimal("0.003"), Decimal("0.003")),
        ("output_tokens", Decimal("2000"), "token", Decimal("1000"), Decimal("0.015"), Decimal("0.030")),
        ("cached_input_tokens", Decimal("3000"), "token", Decimal("1000"), Decimal("0.0003"), Decimal("0.0009")),
        (
            "cache_write_input_tokens",
            Decimal("4000"),
            "token",
            Decimal("1000"),
            Decimal("0.006"),
            Decimal("0.024"),
        ),
    ]
    assert all(dict(line.dimensions)["model"] == "anthropic/claude-sonnet-4-5-20250929" for line in charge.lines)
    assert dict(charge.lines[-1].dimensions)["cache_write_ttl"] == "1h"


def test_free_models_price_nonzero_usage_at_published_zero_rates():
    result = compute_cost(model_name="openrouter/cohere/north-mini-code:free", input_tokens=1000, output_tokens=1000)

    assert result["input_cost_usd"] == Decimal(0)
    assert result["output_cost_usd"] == Decimal(0)
    assert result["total_cost_usd"] == Decimal(0)
    assert result["execution_charge"].total == Decimal(0)
    assert result["execution_charge"].source == "rate_card"
    assert result["pricing_basis"]["cost_source"] == "published_rate"
