"""Unit tests for the Anthropic cache TTL config.

The ``ANTHROPIC_CACHE_TTL`` environment variable controls which
ephemeral-cache TTL the Anthropic breakpoints use. Unset defaults are
breakpoint-specific: stable system/tool prefixes use 1h, while sliding history
breakpoints use 5m. A set-but-unrecognized value fails loud (``ValueError``).
These tests exercise the marker-building helper, the effective-TTL resolver,
the cost-accounting hook, and integration with the cache-marker application
helpers so the defaults cannot accidentally regress.
"""

from __future__ import annotations

import pytest

from framework.llm._prompt_cache import (
    _apply_anthropic_history_cache,
    _apply_anthropic_prompt_cache,
    _apply_anthropic_tool_cache,
    _cache_control_marker,
    _cache_write_ttl_for_pricing,
    _effective_anthropic_cache_ttl,
    _mark_content_parts_for_cache,
)

pytestmark = pytest.mark.unit


@pytest.fixture()
def _clear_ttl_env(monkeypatch):
    """Ensure no inherited env var pollutes the default-case tests."""
    monkeypatch.delenv("ANTHROPIC_CACHE_TTL", raising=False)
    monkeypatch.delenv("ANTHROPIC_HISTORY_CACHE_TTL", raising=False)
    yield


# ---------------------------------------------------------------------------
# _effective_anthropic_cache_ttl
# ---------------------------------------------------------------------------


def test_effective_ttl_uses_breakpoint_default_when_unset(_clear_ttl_env):
    cases = [
        ({}, "1h"),
        ({"default_ttl": "5m", "env_var": "ANTHROPIC_HISTORY_CACHE_TTL"}, "5m"),
    ]
    for kwargs, expected in cases:
        assert _effective_anthropic_cache_ttl(**kwargs) == expected, f"unexpected default for {kwargs!r}"


def test_effective_ttl_accepts_supported_explicit_values(monkeypatch):
    for configured_ttl in ("1h", "5m"):
        monkeypatch.setenv("ANTHROPIC_CACHE_TTL", configured_ttl)
        assert _effective_anthropic_cache_ttl() == configured_ttl


def test_effective_ttl_invalid_raises(monkeypatch):
    # A set-but-unrecognized value fails loud, like _prior_turn_cache_min_turns.
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1d")
    with pytest.raises(ValueError, match="ANTHROPIC_CACHE_TTL"):
        _effective_anthropic_cache_ttl()


# ---------------------------------------------------------------------------
# _cache_control_marker
# ---------------------------------------------------------------------------


def test_cache_control_marker_uses_breakpoint_default_when_unset(_clear_ttl_env):
    cases = [
        ({}, {"type": "ephemeral", "ttl": "1h"}),
        (
            {"default_ttl": "5m", "env_var": "ANTHROPIC_HISTORY_CACHE_TTL"},
            {"type": "ephemeral"},
        ),
    ]
    for kwargs, expected in cases:
        assert _cache_control_marker(**kwargs) == expected, f"unexpected marker for {kwargs!r}"


def test_cache_control_marker_normalizes_supported_explicit_values(monkeypatch):
    cases = [
        ("5m", {"type": "ephemeral"}),
        ("1h", {"type": "ephemeral", "ttl": "1h"}),
        ("1H", {"type": "ephemeral", "ttl": "1h"}),
        ("  1h  ", {"type": "ephemeral", "ttl": "1h"}),
    ]
    for configured_ttl, expected in cases:
        monkeypatch.setenv("ANTHROPIC_CACHE_TTL", configured_ttl)
        assert _cache_control_marker() == expected, f"unexpected marker for {configured_ttl!r}"


def test_cache_control_marker_invalid_raises(monkeypatch):
    # Invalid values propagate the ValueError from _effective_anthropic_cache_ttl.
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1d")
    with pytest.raises(ValueError, match="ANTHROPIC_CACHE_TTL"):
        _cache_control_marker()


# ---------------------------------------------------------------------------
# _cache_write_ttl_for_pricing — cost accounting follows the default flip
# ---------------------------------------------------------------------------


def test_cache_write_ttl_for_pricing_uses_static_prefix_ttl(_clear_ttl_env, monkeypatch):
    # Provider usage aggregates cache-write tokens across breakpoints; report
    # the static-prefix default to avoid undercounting 1h write premiums.
    for configured_ttl in (None, "1h"):
        if configured_ttl is None:
            monkeypatch.delenv("ANTHROPIC_CACHE_TTL", raising=False)
        else:
            monkeypatch.setenv("ANTHROPIC_CACHE_TTL", configured_ttl)
        assert _cache_write_ttl_for_pricing("anthropic/claude-sonnet-4-5-20250929", 1024) == "1h"


def test_cache_write_ttl_for_pricing_no_write_tokens(_clear_ttl_env):
    # No cache-write tokens means no write-TTL pricing applies.
    assert _cache_write_ttl_for_pricing("anthropic/claude-sonnet-4-5-20250929", 0) is None


# ---------------------------------------------------------------------------
# _mark_content_parts_for_cache with extended TTL
# ---------------------------------------------------------------------------


def test_mark_content_parts_uses_breakpoint_default(_clear_ttl_env):
    cases = [
        ("hello system prompt", {}, {"type": "ephemeral", "ttl": "1h"}),
        (
            "prior assistant turn",
            {"default_ttl": "5m", "ttl_env_var": "ANTHROPIC_HISTORY_CACHE_TTL"},
            {"type": "ephemeral"},
        ),
    ]
    for content, kwargs, expected in cases:
        marked = _mark_content_parts_for_cache(content, **kwargs)
        assert marked[0]["cache_control"] == expected, f"unexpected marker for {kwargs!r}"


def test_mark_content_parts_handles_string_and_list_shapes(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1h")
    for content in ("hello system prompt", [{"type": "text", "text": "hello"}]):
        marked = _mark_content_parts_for_cache(content)
        assert marked[0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}


# ---------------------------------------------------------------------------
# _apply_anthropic_prompt_cache with extended TTL
# ---------------------------------------------------------------------------


def test_apply_prompt_cache_uses_current_static_ttl(_clear_ttl_env, monkeypatch):
    cases = [
        (None, {"type": "ephemeral", "ttl": "1h"}),
        ("1h", {"type": "ephemeral", "ttl": "1h"}),
        ("5m", {"type": "ephemeral"}),
    ]
    for configured_ttl, expected in cases:
        if configured_ttl is None:
            monkeypatch.delenv("ANTHROPIC_CACHE_TTL", raising=False)
        else:
            monkeypatch.setenv("ANTHROPIC_CACHE_TTL", configured_ttl)
        messages = [{"role": "system", "content": "stable system prompt"}]
        result = _apply_anthropic_prompt_cache(messages, "anthropic/claude-sonnet-4-5-20250929")
        assert result[0]["content"][0]["cache_control"] == expected


def test_apply_tool_cache_default_ttl(_clear_ttl_env):
    tools = [{"type": "function", "name": "search", "parameters": {"type": "object", "properties": {}}}]

    result = _apply_anthropic_tool_cache(tools, "anthropic/claude-sonnet-4-5-20250929")

    assert result[-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}


def test_apply_history_cache_uses_independent_history_ttl(_clear_ttl_env, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_PRIOR_TURN_CACHE", raising=False)
    monkeypatch.setenv("ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS", "1")
    cases = [
        ({}, {"type": "ephemeral"}),
        ({"ANTHROPIC_CACHE_TTL": "1h"}, {"type": "ephemeral"}),
        ({"ANTHROPIC_HISTORY_CACHE_TTL": "1h"}, {"type": "ephemeral", "ttl": "1h"}),
    ]
    for environment, expected in cases:
        monkeypatch.delenv("ANTHROPIC_CACHE_TTL", raising=False)
        monkeypatch.delenv("ANTHROPIC_HISTORY_CACHE_TTL", raising=False)
        for name, value in environment.items():
            monkeypatch.setenv(name, value)
        messages = [
            {"role": "system", "content": "stable system prompt"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
        ]
        result = _apply_anthropic_history_cache(messages, "anthropic/claude-sonnet-4-5-20250929")
        assert result[2]["content"][0]["cache_control"] == expected, f"unexpected history marker for {environment!r}"


def test_apply_prompt_cache_env_change_picked_up_between_calls(monkeypatch):
    """A deployment that updates ANTHROPIC_CACHE_TTL mid-process (e.g. via
    dynamic config reload) should pick up the new value on the next call
    without a restart.
    """
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1h")
    result_a = _apply_anthropic_prompt_cache(
        [{"role": "system", "content": "stable"}],
        "anthropic/claude-sonnet-4-5-20250929",
    )
    assert result_a[0]["content"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}

    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "5m")
    result_b = _apply_anthropic_prompt_cache(
        [{"role": "system", "content": "stable"}],
        "anthropic/claude-sonnet-4-5-20250929",
    )
    assert result_b[0]["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_apply_prompt_cache_noop_for_openai_regardless_of_ttl(monkeypatch):
    """TTL config only affects Anthropic — OpenAI calls still short-circuit."""
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1h")
    messages = [{"role": "system", "content": "stable"}]
    result = _apply_anthropic_prompt_cache(messages, "openai/gpt-5.4")
    assert result is messages  # reference preserved, no marker applied
