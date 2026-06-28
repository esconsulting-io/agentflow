"""Unit tests for the Anthropic extended cache TTL config.

The ``ANTHROPIC_CACHE_TTL`` environment variable controls which
ephemeral-cache TTL the Anthropic breakpoints use. Default is 5m; set
``ANTHROPIC_CACHE_TTL=1h`` to opt into the long TTL. A set-but-unrecognized
value fails loud (``ValueError``). These tests exercise the marker-building
helper, the effective-TTL resolver, the cost-accounting hook, and integration
with ``_mark_content_parts_for_cache`` and ``_apply_anthropic_prompt_cache``
so the opt-in can't accidentally regress the default.
"""

from __future__ import annotations

import pytest

from framework.llm.litellm_service import (
    _apply_anthropic_prompt_cache,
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
    yield


# ---------------------------------------------------------------------------
# _effective_anthropic_cache_ttl
# ---------------------------------------------------------------------------


def test_effective_ttl_default_when_unset(_clear_ttl_env):
    assert _effective_anthropic_cache_ttl() == "5m"


def test_effective_ttl_extended_opt_in(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1h")
    assert _effective_anthropic_cache_ttl() == "1h"


def test_effective_ttl_short_explicit(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "5m")
    assert _effective_anthropic_cache_ttl() == "5m"


def test_effective_ttl_invalid_raises(monkeypatch):
    # A set-but-unrecognized value fails loud, like _prior_turn_cache_min_turns.
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1d")
    with pytest.raises(ValueError, match="ANTHROPIC_CACHE_TTL"):
        _effective_anthropic_cache_ttl()


# ---------------------------------------------------------------------------
# _cache_control_marker
# ---------------------------------------------------------------------------


def test_cache_control_marker_default_when_unset(_clear_ttl_env):
    # Default now 5m (previously 1h). Operators opt into 1h via
    # ANTHROPIC_CACHE_TTL=1h — see test below. 5m is Anthropic's native
    # default when ttl is omitted, so no field is emitted.
    assert _cache_control_marker() == {"type": "ephemeral"}


def test_cache_control_marker_short_ttl_explicit(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "5m")
    # 5m is Anthropic's default when ttl is omitted — no field needed.
    assert _cache_control_marker() == {"type": "ephemeral"}


def test_cache_control_marker_extended_ttl_opt_in(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1h")
    assert _cache_control_marker() == {"type": "ephemeral", "ttl": "1h"}


def test_cache_control_marker_case_insensitive(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1H")
    assert _cache_control_marker() == {"type": "ephemeral", "ttl": "1h"}


def test_cache_control_marker_strips_whitespace(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "  1h  ")
    assert _cache_control_marker() == {"type": "ephemeral", "ttl": "1h"}


def test_cache_control_marker_invalid_raises(monkeypatch):
    # Invalid values propagate the ValueError from _effective_anthropic_cache_ttl.
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1d")
    with pytest.raises(ValueError, match="ANTHROPIC_CACHE_TTL"):
        _cache_control_marker()


# ---------------------------------------------------------------------------
# _cache_write_ttl_for_pricing — cost accounting follows the default flip
# ---------------------------------------------------------------------------


def test_cache_write_ttl_for_pricing_default_5m(_clear_ttl_env):
    # Anthropic cache writes price at the 5m (1.25x) tier by default.
    assert _cache_write_ttl_for_pricing("anthropic/claude-sonnet-4-5-20250929", 1024) == "5m"


def test_cache_write_ttl_for_pricing_extended_opt_in(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1h")
    assert _cache_write_ttl_for_pricing("anthropic/claude-sonnet-4-5-20250929", 1024) == "1h"


def test_cache_write_ttl_for_pricing_no_write_tokens(_clear_ttl_env):
    # No cache-write tokens means no write-TTL pricing applies.
    assert _cache_write_ttl_for_pricing("anthropic/claude-sonnet-4-5-20250929", 0) is None


# ---------------------------------------------------------------------------
# _mark_content_parts_for_cache with extended TTL
# ---------------------------------------------------------------------------


def test_mark_content_parts_default_ttl(_clear_ttl_env):
    marked = _mark_content_parts_for_cache("hello system prompt")
    assert marked[0]["cache_control"] == {"type": "ephemeral"}


def test_mark_content_parts_extended_ttl(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1h")
    marked = _mark_content_parts_for_cache("hello system prompt")
    assert marked[0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}


def test_mark_content_parts_list_shape_extended_ttl(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1h")
    content = [{"type": "text", "text": "hello"}]
    marked = _mark_content_parts_for_cache(content)
    assert marked[0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}


# ---------------------------------------------------------------------------
# _apply_anthropic_prompt_cache with extended TTL
# ---------------------------------------------------------------------------


def test_apply_prompt_cache_default_ttl(_clear_ttl_env):
    messages = [{"role": "system", "content": "stable system prompt"}]
    result = _apply_anthropic_prompt_cache(messages, "anthropic/claude-sonnet-4-5-20250929")
    cache_ctrl = result[0]["content"][0]["cache_control"]
    assert cache_ctrl == {"type": "ephemeral"}


def test_apply_prompt_cache_extended_ttl(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1h")
    messages = [{"role": "system", "content": "stable system prompt"}]
    result = _apply_anthropic_prompt_cache(messages, "anthropic/claude-sonnet-4-5-20250929")
    cache_ctrl = result[0]["content"][0]["cache_control"]
    assert cache_ctrl == {"type": "ephemeral", "ttl": "1h"}


def test_apply_prompt_cache_env_change_picked_up_between_calls(monkeypatch):
    """A deployment that updates ANTHROPIC_CACHE_TTL mid-process (e.g. via
    dynamic config reload) should pick up the new value on the next call
    without a restart.
    """
    messages = [{"role": "system", "content": "stable"}]

    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1h")
    result_a = _apply_anthropic_prompt_cache(messages, "anthropic/claude-sonnet-4-5-20250929")
    assert result_a[0]["content"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}

    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "5m")
    result_b = _apply_anthropic_prompt_cache(messages, "anthropic/claude-sonnet-4-5-20250929")
    assert result_b[0]["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_apply_prompt_cache_noop_for_openai_regardless_of_ttl(monkeypatch):
    """TTL config only affects Anthropic — OpenAI calls still short-circuit."""
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1h")
    messages = [{"role": "system", "content": "stable"}]
    result = _apply_anthropic_prompt_cache(messages, "openai/gpt-5.4")
    assert result is messages  # reference preserved, no marker applied
