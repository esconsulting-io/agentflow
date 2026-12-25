"""Unit tests for the Anthropic cache TTL config.

The system-prompt and conversation-history environment variables independently
control ephemeral-cache TTLs. Both default to 5m. A set-but-unrecognized value
fails loud (``ValueError``).
These tests exercise the marker-building helper, the effective-TTL resolver,
the cost-accounting hook, and integration with the cache-marker application
helpers so the defaults cannot accidentally regress.
"""

from __future__ import annotations

import pytest

from agentflow_core.llm._prompt_cache import (
    AnthropicCacheTtls,
    _apply_anthropic_history_cache,
    _apply_anthropic_prompt_cache,
    _apply_anthropic_tool_cache,
    _cache_control_marker,
    _cache_write_quantities_for_pricing,
    _effective_anthropic_cache_ttl,
    _mark_content_parts_for_cache,
    emitted_cache_write_ttl,
    resolve_anthropic_cache_ttls,
)
from tests.fixtures.process_settings import configure_process_settings, reset_process_settings


@pytest.fixture()
def _clear_ttl_env(monkeypatch):
    """Ensure no inherited env var pollutes the default-case tests."""
    reset_process_settings(monkeypatch, "ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL")
    reset_process_settings(monkeypatch, "ANTHROPIC_CONVERSATION_HISTORY_CACHE_TTL")
    yield


# ---------------------------------------------------------------------------
# _effective_anthropic_cache_ttl
# ---------------------------------------------------------------------------


def test_effective_ttl_uses_breakpoint_default_when_unset(_clear_ttl_env):
    cases = [
        ({}, "5m"),
        ({"default_ttl": "5m", "env_var": "ANTHROPIC_CONVERSATION_HISTORY_CACHE_TTL"}, "5m"),
    ]
    for kwargs, expected in cases:
        assert _effective_anthropic_cache_ttl(**kwargs) == expected, f"unexpected default for {kwargs!r}"


def test_effective_ttl_accepts_supported_explicit_values(monkeypatch):
    for configured_ttl in ("1h", "5m"):
        configure_process_settings(monkeypatch, ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL=configured_ttl)
        assert _effective_anthropic_cache_ttl() == configured_ttl


def test_effective_ttl_invalid_raises(monkeypatch):
    # A set-but-unrecognized value fails loud, like _prior_turn_cache_min_turns.
    with pytest.raises(ValueError, match="ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL"):
        configure_process_settings(monkeypatch, ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL="1d")


# ---------------------------------------------------------------------------
# _cache_control_marker
# ---------------------------------------------------------------------------


def test_cache_control_marker_renders_an_already_resolved_ttl():
    """The marker is a pure render, so two parts of one request cannot diverge."""
    assert _cache_control_marker("1h") == {"type": "ephemeral", "ttl": "1h"}
    assert _cache_control_marker("5m") == {"type": "ephemeral"}


def test_resolve_cache_ttls_reads_env_once_per_breakpoint_class(_clear_ttl_env, monkeypatch):
    """Both classes resolve together, from their own env var and default."""
    assert resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929") == AnthropicCacheTtls(
        static="5m", history="5m"
    )

    configure_process_settings(monkeypatch, ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL="  1H  ")
    configure_process_settings(monkeypatch, ANTHROPIC_CONVERSATION_HISTORY_CACHE_TTL="1h")
    assert resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929") == AnthropicCacheTtls(
        static="1h", history="1h"
    )


def test_resolve_cache_ttls_is_inert_for_a_model_that_never_marks(_clear_ttl_env, monkeypatch):
    """A non-caching model emits no marker, so its TTL must not fail a request."""
    configure_process_settings(monkeypatch, ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL="1h")

    assert resolve_anthropic_cache_ttls("openai/gpt-5.4") == AnthropicCacheTtls(static="5m", history="5m")


def test_resolve_cache_ttls_invalid_raises(monkeypatch):
    cases = [
        ({"ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL": "1d"}, "ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL"),
        ({"ANTHROPIC_CONVERSATION_HISTORY_CACHE_TTL": "1d"}, "ANTHROPIC_CONVERSATION_HISTORY_CACHE_TTL"),
        (
            {"ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL": "5m", "ANTHROPIC_CONVERSATION_HISTORY_CACHE_TTL": "1h"},
            "longer-lived cache checkpoints must precede shorter-lived checkpoints",
        ),
    ]
    for environment, error in cases:
        with monkeypatch.context() as patch:
            reset_process_settings(patch, "ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL")
            reset_process_settings(patch, "ANTHROPIC_CONVERSATION_HISTORY_CACHE_TTL")
            with pytest.raises(ValueError, match=error):
                configure_process_settings(patch, **environment)
                resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929")


# ---------------------------------------------------------------------------
# _cache_write_quantities_for_pricing — provider usage owns TTL attribution
# ---------------------------------------------------------------------------


def test_cache_write_quantities_preserve_mixed_anthropic_ttls():
    assert _cache_write_quantities_for_pricing(
        "anthropic/claude-sonnet-4-5-20250929",
        cache_write_tokens=1024,
        cache_write_5m_tokens=324,
        cache_write_1h_tokens=700,
        ttl_breakdown_present=True,
        requested_ttl="1h",
    ) == {"5m": 324, "1h": 700}


@pytest.mark.parametrize("model", ["anthropic/claude-sonnet-4-5-20250929", "bedrock/anthropic.claude-sonnet"])
@pytest.mark.parametrize("requested_ttl", ["5m", "1h"])
def test_cache_write_quantities_without_a_breakdown_use_the_requested_ttl(model, requested_ttl):
    """AgentFlow chose the marker, so an unsplit aggregate is not ambiguous.

    Raising here would fail a call the provider was already paid for, turning a
    known price into a lost one. The TTL AgentFlow asked for is the answer.
    """
    assert _cache_write_quantities_for_pricing(
        model,
        cache_write_tokens=1024,
        cache_write_5m_tokens=0,
        cache_write_1h_tokens=0,
        ttl_breakdown_present=False,
        requested_ttl=requested_ttl,
    ) == {requested_ttl: 1024}


_MIXED_TTLS = AnthropicCacheTtls(static="1h", history="5m")
_CLAUDE_SONNET = "anthropic/claude-sonnet-4-5-20250929"


def _marked_request(messages, tools=None):
    """Place markers exactly as the chat dispatch does and return the wire messages and tools."""
    tagged = _apply_anthropic_prompt_cache(messages, _CLAUDE_SONNET, ttls=_MIXED_TTLS)
    tagged = _apply_anthropic_history_cache(tagged, _CLAUDE_SONNET, ttls=_MIXED_TTLS)
    return tagged, _apply_anthropic_tool_cache(tools, _CLAUDE_SONNET, ttls=_MIXED_TTLS)


def test_a_request_that_placed_only_static_markers_prices_an_unsplit_write_at_that_ttl():
    """Mixed configured TTLs are not ambiguous when the request only emitted one breakpoint class."""
    messages, tools = _marked_request(
        [{"role": "system", "content": "You are a careful assistant."}, {"role": "user", "content": "hi"}],
        tools=[{"type": "function", "function": {"name": "lookup", "parameters": {}}}],
    )

    requested_ttl = emitted_cache_write_ttl(messages, tools)

    assert requested_ttl == "1h"
    assert _cache_write_quantities_for_pricing(
        _CLAUDE_SONNET,
        cache_write_tokens=1024,
        cache_write_5m_tokens=0,
        cache_write_1h_tokens=0,
        ttl_breakdown_present=False,
        requested_ttl=requested_ttl,
    ) == {"1h": 1024}


def test_emitted_cache_write_ttl_reads_only_the_markers_on_the_wire():
    one_hour = {"type": "ephemeral", "ttl": "1h"}
    five_minutes = {"type": "ephemeral"}

    def message(marker):
        return {"role": "user", "content": [{"type": "text", "text": "x", "cache_control": marker}]}

    assert emitted_cache_write_ttl([{"role": "user", "content": "plain"}]) is None
    assert emitted_cache_write_ttl("bare responses input") is None
    assert emitted_cache_write_ttl([message(five_minutes)], [{"name": "t"}]) == "5m"
    assert emitted_cache_write_ttl([message(five_minutes)], [{"name": "t", "cache_control": five_minutes}]) == "5m"
    assert emitted_cache_write_ttl([message(five_minutes)], [{"name": "t", "cache_control": one_hour}]) is None
    with pytest.raises(ValueError, match="not a supported Anthropic prompt-cache TTL"):
        emitted_cache_write_ttl([message({"type": "ephemeral", "ttl": "24h"})])


def test_mixed_ttl_request_without_a_provider_split_has_no_exact_cache_write_price():
    """B1: guessing the pricier TTL recorded an overcharge as an exact rate-card charge; it must stay unknown."""
    one_hour = {"type": "ephemeral", "ttl": "1h"}
    five_minutes = {"type": "ephemeral"}
    requested_ttl = emitted_cache_write_ttl(
        [
            {"role": "system", "content": [{"type": "text", "text": "s", "cache_control": one_hour}]},
            {"role": "user", "content": [{"type": "text", "text": "u", "cache_control": five_minutes}]},
        ]
    )

    assert requested_ttl is None
    with pytest.raises(ValueError, match="without a per-TTL split"):
        _cache_write_quantities_for_pricing(
            _CLAUDE_SONNET,
            cache_write_tokens=1024,
            cache_write_5m_tokens=0,
            cache_write_1h_tokens=0,
            ttl_breakdown_present=False,
            requested_ttl=requested_ttl,
        )


def test_cache_write_quantities_allow_zero_anthropic_writes_without_breakdown():
    assert _cache_write_quantities_for_pricing(
        "anthropic/claude-sonnet-4-5-20250929",
        cache_write_tokens=0,
        cache_write_5m_tokens=0,
        cache_write_1h_tokens=0,
        ttl_breakdown_present=False,
        requested_ttl="1h",
    ) == {"5m": 0, "1h": 0}


# ---------------------------------------------------------------------------
# _mark_content_parts_for_cache with extended TTL
# ---------------------------------------------------------------------------


def test_mark_content_parts_marks_with_the_ttl_it_is_given(_clear_ttl_env):
    for content, ttl, expected in (
        ("hello system prompt", "1h", {"type": "ephemeral", "ttl": "1h"}),
        ("prior assistant turn", "5m", {"type": "ephemeral"}),
    ):
        marked = _mark_content_parts_for_cache(content, ttl=ttl)
        assert marked[0]["cache_control"] == expected, f"unexpected marker for {ttl!r}"


def test_mark_content_parts_handles_string_and_list_shapes():
    for content in ("hello system prompt", [{"type": "text", "text": "hello"}]):
        marked = _mark_content_parts_for_cache(content, ttl="1h")
        assert marked[0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}


# ---------------------------------------------------------------------------
# _apply_anthropic_prompt_cache with extended TTL
# ---------------------------------------------------------------------------


def test_apply_prompt_cache_uses_current_static_ttl(_clear_ttl_env, monkeypatch):
    # Retired names must not override the new default or explicit setting.
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1h")
    monkeypatch.setenv("ANTHROPIC_HISTORY_CACHE_TTL", "1h")
    cases = [
        (None, {"type": "ephemeral"}),
        ("1h", {"type": "ephemeral", "ttl": "1h"}),
        ("5m", {"type": "ephemeral"}),
    ]
    for configured_ttl, expected in cases:
        if configured_ttl is None:
            reset_process_settings(monkeypatch, "ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL")
        else:
            configure_process_settings(monkeypatch, ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL=configured_ttl)
        messages = [{"role": "system", "content": "stable system prompt"}]
        result = _apply_anthropic_prompt_cache(
            messages,
            "anthropic/claude-sonnet-4-5-20250929",
            ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
        )
        assert result[0]["content"][0]["cache_control"] == expected


def test_bedrock_static_cache_defaults_to_its_model_specific_5m_ttl(_clear_ttl_env):
    messages = [{"role": "system", "content": "stable system prompt"}]

    result = _apply_anthropic_prompt_cache(
        messages,
        "bedrock/anthropic.claude-sonnet-5-5",
        ttls=resolve_anthropic_cache_ttls("bedrock/anthropic.claude-sonnet-5-5"),
    )

    assert result[0]["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_bedrock_rejects_explicit_1h_when_model_supports_only_5m(_clear_ttl_env, monkeypatch):

    # The rejection now lands at the dispatch boundary, before any marker is
    # built, which is the point of resolving once per request.
    configure_process_settings(monkeypatch, ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL="1h")
    with pytest.raises(ValueError, match="does not support configured ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL='1h'"):
        resolve_anthropic_cache_ttls("bedrock/anthropic.claude-sonnet-5-5")


def test_apply_tool_cache_default_ttl(_clear_ttl_env):
    tools = [{"type": "function", "name": "search", "parameters": {"type": "object", "properties": {}}}]

    result = _apply_anthropic_tool_cache(
        tools,
        "anthropic/claude-sonnet-4-5-20250929",
        ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
    )

    assert result[-1]["cache_control"] == {"type": "ephemeral"}


def test_apply_history_cache_uses_independent_history_ttl(_clear_ttl_env, monkeypatch):
    reset_process_settings(monkeypatch, "ANTHROPIC_PRIOR_TURN_CACHE")
    configure_process_settings(monkeypatch, ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS="1")
    cases = [
        ({}, {"type": "ephemeral"}),
        ({"ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL": "1h"}, {"type": "ephemeral"}),
        (
            {"ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL": "1h", "ANTHROPIC_CONVERSATION_HISTORY_CACHE_TTL": "1h"},
            {"type": "ephemeral", "ttl": "1h"},
        ),
    ]
    for environment, expected in cases:
        reset_process_settings(monkeypatch, "ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL")
        reset_process_settings(monkeypatch, "ANTHROPIC_CONVERSATION_HISTORY_CACHE_TTL")
        configure_process_settings(monkeypatch, **environment)
        messages = [
            {"role": "system", "content": "stable system prompt"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
        ]
        result = _apply_anthropic_history_cache(
            messages,
            "anthropic/claude-sonnet-4-5-20250929",
            ttls=resolve_anthropic_cache_ttls("anthropic/claude-sonnet-4-5-20250929"),
        )
        assert result[2]["content"][0]["cache_control"] == expected, f"unexpected history marker for {environment!r}"


def test_apply_prompt_cache_env_change_picked_up_between_requests(monkeypatch):
    """A TTL change takes effect on the next request, and only between requests.

    Resolution moved to the dispatch boundary, so a mid-process config reload is
    still picked up without a restart -- but it can no longer land between two
    parts of the same request and mark them with different TTLs than the one
    settlement prices.
    """
    model = "anthropic/claude-sonnet-4-5-20250929"
    configure_process_settings(monkeypatch, ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL="1h")
    result_a = _apply_anthropic_prompt_cache(
        [{"role": "system", "content": "stable"}],
        model,
        ttls=resolve_anthropic_cache_ttls(model),
    )
    assert result_a[0]["content"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}

    configure_process_settings(monkeypatch, ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL="5m")
    result_b = _apply_anthropic_prompt_cache(
        [{"role": "system", "content": "stable"}],
        model,
        ttls=resolve_anthropic_cache_ttls(model),
    )
    assert result_b[0]["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_one_request_marks_every_part_with_the_same_ttl(monkeypatch):
    """The volatility this fix closes: env moving mid-request must not split a request."""
    model = "anthropic/claude-sonnet-4-5-20250929"
    configure_process_settings(monkeypatch, ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL="1h")
    ttls = resolve_anthropic_cache_ttls(model)

    messages = _apply_anthropic_prompt_cache(
        [{"role": "system", "content": "stable"}],
        model,
        ttls=ttls,
    )
    # The catalog/env move after the boundary resolved, mid-request.
    configure_process_settings(monkeypatch, ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL="5m")
    tools = _apply_anthropic_tool_cache(
        [{"type": "function", "name": "search", "parameters": {"type": "object", "properties": {}}}],
        model,
        ttls=ttls,
    )

    assert messages[0]["content"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert tools[-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}


def test_apply_prompt_cache_noop_for_openai_regardless_of_ttl(monkeypatch):
    """TTL config only affects Anthropic — OpenAI calls still short-circuit."""
    configure_process_settings(monkeypatch, ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL="1h")
    messages = [{"role": "system", "content": "stable"}]
    result = _apply_anthropic_prompt_cache(
        messages, "openai/gpt-5.4", ttls=resolve_anthropic_cache_ttls("openai/gpt-5.4")
    )
    assert result is messages  # reference preserved, no marker applied
