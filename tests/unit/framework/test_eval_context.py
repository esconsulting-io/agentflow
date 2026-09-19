"""Tests for eval environment ContextVar scoping helpers."""

from __future__ import annotations

import pytest

from framework.evals.context import (
    active_eval_environment,
    active_prompt_eval_environment,
    bypass_integration_gating_for_eval_environment,
    eval_environment_prompt_catalog_scope,
    eval_environment_scope,
    eval_environment_tool_catalog_scope,
)


def test_eval_environment_tool_catalog_scope_is_noop_when_none() -> None:
    assert bypass_integration_gating_for_eval_environment() is False
    with eval_environment_tool_catalog_scope(None):
        assert bypass_integration_gating_for_eval_environment() is False
    assert bypass_integration_gating_for_eval_environment() is False


def test_eval_environment_tool_catalog_scope_resets_after_exception() -> None:
    assert bypass_integration_gating_for_eval_environment() is False
    with pytest.raises(ValueError, match="boom"), eval_environment_tool_catalog_scope("core"):
        assert bypass_integration_gating_for_eval_environment() is True
        raise ValueError("boom")
    assert bypass_integration_gating_for_eval_environment() is False


def test_eval_environment_tool_catalog_scope_does_not_set_active_eval_environment() -> None:
    assert active_eval_environment() is None
    with eval_environment_tool_catalog_scope("core"):
        assert bypass_integration_gating_for_eval_environment() is True
        assert active_eval_environment() is None
    assert bypass_integration_gating_for_eval_environment() is False


def test_eval_environment_tool_catalog_scope_preserves_active_eval_environment() -> None:
    with eval_environment_scope("outer"):
        with eval_environment_tool_catalog_scope("core"):
            assert active_eval_environment() == "outer"
            assert bypass_integration_gating_for_eval_environment() is True
        assert active_eval_environment() == "outer"
        assert bypass_integration_gating_for_eval_environment() is False


def test_eval_environment_prompt_catalog_scope_is_independent_and_resets() -> None:
    assert active_prompt_eval_environment() is None
    assert active_eval_environment() is None

    with eval_environment_prompt_catalog_scope("core"):
        assert active_prompt_eval_environment() == "core"
        assert active_eval_environment() is None

    assert active_prompt_eval_environment() is None
