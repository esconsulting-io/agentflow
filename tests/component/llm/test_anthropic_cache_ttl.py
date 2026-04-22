"""Unit tests for the Anthropic extended cache TTL config.

The ``ANTHROPIC_CACHE_TTL`` environment variable controls which
ephemeral-cache TTL the Anthropic breakpoints use. Default is 1h; set
``ANTHROPIC_CACHE_TTL=5m`` to revert to the short TTL. These tests
exercise the marker-building helper and its integration with
``_mark_content_parts_for_cache`` and ``_apply_anthropic_prompt_cache``
so the opt-out can't accidentally regress the default.
"""

from __future__ import annotations

import pytest

from framework.llm import litellm_service
from framework.llm.litellm_service import (
    _apply_anthropic_prompt_cache,
    _cache_control_marker,
    _mark_content_parts_for_cache,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset_invalid_log_flag():
    """Ensure the ``invalid TTL`` warn-once flag doesn't leak between tests."""
    litellm_service._LOGGED_INVALID_CACHE_TTL = False
    yield
    litellm_service._LOGGED_INVALID_CACHE_TTL = False


@pytest.fixture()
def _clear_ttl_env(monkeypatch):
    """Ensure no inherited env var pollutes the default-case tests."""
    monkeypatch.delenv("ANTHROPIC_CACHE_TTL", raising=False)
    yield


# ---------------------------------------------------------------------------
# _cache_control_marker
# ---------------------------------------------------------------------------


def test_cache_control_marker_default_when_unset(_clear_ttl_env):
    # Default now 1h (previously 5m). Operators opt into 5m via
    # ANTHROPIC_CACHE_TTL=5m — see test below.
    assert _cache_control_marker() == {"type": "ephemeral", "ttl": "1h"}


def test_cache_control_marker_short_ttl_opt_out(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "5m")
    # 5m is Anthropic's default when ttl is omitted — no field needed.
    assert _cache_control_marker() == {"type": "ephemeral"}


def test_cache_control_marker_extended_ttl(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1h")
    assert _cache_control_marker() == {"type": "ephemeral", "ttl": "1h"}


def test_cache_control_marker_case_insensitive(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1H")
    assert _cache_control_marker() == {"type": "ephemeral", "ttl": "1h"}


def test_cache_control_marker_strips_whitespace(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "  1h  ")
    assert _cache_control_marker() == {"type": "ephemeral", "ttl": "1h"}


def test_cache_control_marker_invalid_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "1d")
    marker = _cache_control_marker()
    # Invalid values fall back to the 1h default (not 5m).
    assert marker == {"type": "ephemeral", "ttl": "1h"}


def test_cache_control_marker_logs_invalid_only_once(monkeypatch):
    """Warn-once behaviour: repeated invalid reads flip the flag exactly once.

    Using the module-level flag as the assertion target rather than the
    structured logger record stream — agentflow's custom logger bypasses
    Python's logging framework so pytest's ``caplog`` doesn't see it. The
    observable guarantee we care about is "the flag flips on the first
    invalid read and stays flipped", which directly gates the warning.
    """
    monkeypatch.setenv("ANTHROPIC_CACHE_TTL", "forever")
    assert litellm_service._LOGGED_INVALID_CACHE_TTL is False

    _cache_control_marker()
    assert litellm_service._LOGGED_INVALID_CACHE_TTL is True

    # Subsequent calls do not re-flip the flag (it stays True) and the
    # branch that triggers the warning short-circuits on the flag, so
    # no additional log work runs.
    _cache_control_marker()
    _cache_control_marker()
    assert litellm_service._LOGGED_INVALID_CACHE_TTL is True


# ---------------------------------------------------------------------------
# _mark_content_parts_for_cache with extended TTL
# ---------------------------------------------------------------------------


def test_mark_content_parts_default_ttl(_clear_ttl_env):
    marked = _mark_content_parts_for_cache("hello system prompt")
    assert marked[0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}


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
    assert cache_ctrl == {"type": "ephemeral", "ttl": "1h"}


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
