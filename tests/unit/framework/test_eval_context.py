"""Tests for eval fixture ContextVar scoping helpers."""

from __future__ import annotations

import pytest

from framework.evals.context import (
    active_fixture_set,
    active_prompt_fixture_set,
    bypass_integration_gating_for_fixture_eval,
    fixture_eval_tool_catalog_scope,
    fixture_prompt_catalog_scope,
    fixture_scope,
)


def test_fixture_eval_tool_catalog_scope_is_noop_when_none() -> None:
    assert bypass_integration_gating_for_fixture_eval() is False
    with fixture_eval_tool_catalog_scope(None):
        assert bypass_integration_gating_for_fixture_eval() is False
    assert bypass_integration_gating_for_fixture_eval() is False


def test_fixture_eval_tool_catalog_scope_resets_after_exception() -> None:
    assert bypass_integration_gating_for_fixture_eval() is False
    with pytest.raises(ValueError, match="boom"), fixture_eval_tool_catalog_scope("core"):
        assert bypass_integration_gating_for_fixture_eval() is True
        raise ValueError("boom")
    assert bypass_integration_gating_for_fixture_eval() is False


def test_fixture_eval_tool_catalog_scope_does_not_set_active_fixture_set() -> None:
    assert active_fixture_set() is None
    with fixture_eval_tool_catalog_scope("core"):
        assert bypass_integration_gating_for_fixture_eval() is True
        assert active_fixture_set() is None
    assert bypass_integration_gating_for_fixture_eval() is False


def test_fixture_eval_tool_catalog_scope_preserves_active_fixture_set() -> None:
    with fixture_scope("outer"):
        with fixture_eval_tool_catalog_scope("core"):
            assert active_fixture_set() == "outer"
            assert bypass_integration_gating_for_fixture_eval() is True
        assert active_fixture_set() == "outer"
        assert bypass_integration_gating_for_fixture_eval() is False


def test_fixture_prompt_catalog_scope_is_independent_and_resets() -> None:
    assert active_prompt_fixture_set() is None
    assert active_fixture_set() is None

    with fixture_prompt_catalog_scope("core"):
        assert active_prompt_fixture_set() == "core"
        assert active_fixture_set() is None

    assert active_prompt_fixture_set() is None
