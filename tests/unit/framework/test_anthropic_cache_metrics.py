"""Unit tests for Anthropic prompt-cache hit/miss/partial metrics.

Mirrors ``tests/unit/framework/test_kb_registry_cache_metrics.py``: every
Anthropic response surfaces ``cache_read_input_tokens`` /
``cache_creation_input_tokens`` in its usage payload, and
``_emit_anthropic_cache_metric`` converts those into an
``anthropic_prompt_cache`` counter (event:hit|miss|partial) plus per-kind
token-total counters on ``anthropic_prompt_cache.tokens``. Hit-rate in
DataDog is the primary dashboard signal for W2.7 — these tests pin the
emission contract so a regression shows up in CI before it lands in
production.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from framework.llm._prompt_cache import _emit_anthropic_cache_metric, _supports_anthropic_prompt_cache


@pytest.fixture()
def _mock_metrics_client():
    """Patch MetricsClient.get() so we can inspect increment calls."""
    client = MagicMock()
    with patch("framework.observability.metrics.MetricsClient.get", return_value=client):
        yield client


def _cache_event_calls(client: MagicMock) -> list:
    """Calls to the ``anthropic_prompt_cache`` event counter (no value arg)."""
    return [c for c in client.increment.call_args_list if c.args and c.args[0] == "anthropic_prompt_cache"]


def _cache_token_calls(client: MagicMock) -> list:
    """Calls to the ``anthropic_prompt_cache.tokens`` value-bearing counter."""
    return [c for c in client.increment.call_args_list if c.args and c.args[0] == "anthropic_prompt_cache.tokens"]


@pytest.mark.parametrize(
    ("model", "family"),
    [("anthropic/claude-sonnet-4-5-20250929", "sonnet"), ("anthropic/claude-fable-5-2", "fable")],
)
def test_pure_hit_emits_hit_event_and_read_tokens(_mock_metrics_client, model, family):
    """A response with cache_read > 0 and cache_creation == 0 is a pure hit.

    This is the success signal the dashboard charts: the prompt prefix
    matched an existing Anthropic breakpoint and replayed at cached-token
    pricing. Emission must produce exactly one ``event:hit`` counter plus
    a value-bearing ``kind:read_tokens`` counter equal to the read total.
    """
    _emit_anthropic_cache_metric(
        model,
        cache_read_tokens=1200,
        cache_creation_tokens=0,
    )

    events = _cache_event_calls(_mock_metrics_client)
    assert len(events) == 1
    tags = events[0].kwargs.get("tags", [])
    assert "event:hit" in tags
    assert f"model:{family}" in tags

    tokens = _cache_token_calls(_mock_metrics_client)
    # Only read_tokens emits — creation_tokens is zero and suppressed.
    assert len(tokens) == 1
    assert tokens[0].kwargs.get("value") == 1200
    token_tags = tokens[0].kwargs.get("tags", [])
    assert "kind:read_tokens" in token_tags
    assert f"model:{family}" in token_tags


def test_pure_miss_emits_miss_event_and_creation_tokens(_mock_metrics_client):
    """A response with cache_creation > 0 and cache_read == 0 is a pure miss.

    The request wrote a new breakpoint but did not match an existing one.
    Dashboards use the miss rate to detect when the cache is getting
    evicted / the prompt prefix is drifting faster than the 5-minute TTL.
    """
    _emit_anthropic_cache_metric(
        "anthropic/claude-haiku-4-5-20251001",
        cache_read_tokens=0,
        cache_creation_tokens=800,
    )

    events = _cache_event_calls(_mock_metrics_client)
    assert len(events) == 1
    tags = events[0].kwargs.get("tags", [])
    assert "event:miss" in tags
    assert "model:haiku" in tags

    tokens = _cache_token_calls(_mock_metrics_client)
    assert len(tokens) == 1
    assert tokens[0].kwargs.get("value") == 800
    token_tags = tokens[0].kwargs.get("tags", [])
    assert "kind:creation_tokens" in token_tags
    assert "model:haiku" in token_tags


def test_partial_emits_partial_event_and_both_token_counters(_mock_metrics_client):
    """Both counters > 0 → ``partial``: the request matched one breakpoint
    and wrote another (e.g. tools cached from a previous turn, but the
    prior-turn breakpoint shifted). Both token counters emit so the
    dashboard can still account for full Anthropic input token spend."""
    _emit_anthropic_cache_metric(
        "anthropic/claude-opus-4-5-20251101",
        cache_read_tokens=500,
        cache_creation_tokens=300,
    )

    events = _cache_event_calls(_mock_metrics_client)
    assert len(events) == 1
    tags = events[0].kwargs.get("tags", [])
    assert "event:partial" in tags
    assert "model:opus" in tags

    tokens = _cache_token_calls(_mock_metrics_client)
    assert len(tokens) == 2
    kinds = {tag for call in tokens for tag in call.kwargs.get("tags", []) if tag.startswith("kind:")}
    assert kinds == {"kind:read_tokens", "kind:creation_tokens"}
    values_by_kind = {}
    for call in tokens:
        kind_tag = next(t for t in call.kwargs.get("tags", []) if t.startswith("kind:"))
        values_by_kind[kind_tag] = call.kwargs.get("value")
    assert values_by_kind == {"kind:read_tokens": 500, "kind:creation_tokens": 300}


def test_zero_both_counters_emits_miss_with_no_token_counters(_mock_metrics_client):
    """A response with no cache activity (both zero) is a cold miss — the
    request was too short to qualify for caching, or Anthropic returned no
    cache fields at all. Event counter still fires (so dashboard hit-rate
    denominator counts every request) but token counters stay silent
    (avoid emitting information-free zero-valued series)."""
    _emit_anthropic_cache_metric("anthropic/claude-sonnet-4-5-20250929", cache_read_tokens=0, cache_creation_tokens=0)

    events = _cache_event_calls(_mock_metrics_client)
    assert len(events) == 1
    assert "event:miss" in events[0].kwargs.get("tags", [])

    tokens = _cache_token_calls(_mock_metrics_client)
    assert tokens == []


def test_model_coarsened_to_bounded_family_set(_mock_metrics_client):
    """Dashboards stay comparable across Anthropic model releases only if
    the model tag is bucketed to a bounded set. Full model strings embed
    a date suffix and would fragment the metric every time Anthropic
    rolls a new version."""
    _emit_anthropic_cache_metric("anthropic/claude-sonnet-4-5-20250929", 1, 0)
    _emit_anthropic_cache_metric("anthropic/claude-haiku-4-5-20251001", 1, 0)
    _emit_anthropic_cache_metric("anthropic/claude-opus-4-5-20251101", 1, 0)
    _emit_anthropic_cache_metric("anthropic/claude-unknown-experimental-tag", 1, 0)

    events = _cache_event_calls(_mock_metrics_client)
    assert len(events) == 4
    models = [next(t for t in call.kwargs.get("tags", []) if t.startswith("model:")) for call in events]
    assert models == ["model:sonnet", "model:haiku", "model:opus", "model:other"]


def test_non_anthropic_provider_is_not_anthropic_model():
    """The emission is gated at the call site on ``_supports_anthropic_prompt_cache``.
    OpenAI / xAI / Google model strings must classify as non-Anthropic
    so the call site skips the emission entirely — otherwise the counter
    would silently include OpenAI responses (which have no
    ``cache_creation_input_tokens`` concept) and the dashboard would
    mis-report Anthropic hit rate."""
    assert _supports_anthropic_prompt_cache("openai/gpt-5.4") is False
    assert _supports_anthropic_prompt_cache("xai/grok-4") is False
    assert _supports_anthropic_prompt_cache("gemini/gemini-3.1-pro-preview") is False
    # Plain model name with no provider prefix defaults to OpenAI — still not Anthropic.
    assert _supports_anthropic_prompt_cache("gpt-5.4") is False
    # Anthropic-prefixed models DO classify, as do cache-supporting
    # Bedrock Claude models (registry-gated).
    assert _supports_anthropic_prompt_cache("anthropic/claude-sonnet-4-5-20250929") is True
    assert _supports_anthropic_prompt_cache("bedrock/anthropic.claude-sonnet-5-5") is True
    assert _supports_anthropic_prompt_cache("bedrock/anthropic.claude-unlisted-v1:0") is False


def test_metrics_client_outage_is_swallowed():
    """A broken MetricsClient must not propagate an exception into the
    LLM request path. ``_emit_anthropic_cache_metric`` wraps every call
    in ``safe_increment`` (for the event counter) or
    ``contextlib.suppress(Exception)`` (for the value-bearing token
    counters) so a DataDog / UDP outage can never surface as an HTTP
    error on the LLM response."""
    with patch(
        "framework.observability.metrics.MetricsClient.get",
        side_effect=RuntimeError("datadog down"),
    ):
        # All three classifications must be safe.
        _emit_anthropic_cache_metric("anthropic/claude-sonnet-4-5-20250929", 100, 0)
        _emit_anthropic_cache_metric("anthropic/claude-sonnet-4-5-20250929", 0, 50)
        _emit_anthropic_cache_metric("anthropic/claude-sonnet-4-5-20250929", 200, 50)
        _emit_anthropic_cache_metric("anthropic/claude-sonnet-4-5-20250929", 0, 0)
