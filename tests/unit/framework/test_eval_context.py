"""Tests for eval environment ContextVar scoping helpers."""

from __future__ import annotations

import pytest

from framework.evals.context import (
    active_eval_environment,
    active_eval_tool_catalog,
    active_prompt_eval_environment,
    eval_environment_prompt_catalog_scope,
    eval_environment_scope,
    eval_environment_tool_catalog_scope,
)


def test_eval_environment_tool_catalog_scope_is_exact_and_resets_after_exception() -> None:
    with eval_environment_scope("outer"):
        with pytest.raises(ValueError, match="boom"), eval_environment_tool_catalog_scope("core"):
            assert active_eval_tool_catalog() == "core"
            assert active_eval_environment() == "outer"
            raise ValueError("boom")
        assert active_eval_tool_catalog() is None
        assert active_eval_environment() == "outer"

    with eval_environment_tool_catalog_scope(None):
        assert active_eval_tool_catalog() is None


def test_eval_environment_prompt_catalog_scope_is_independent_and_resets() -> None:
    assert active_prompt_eval_environment() is None
    assert active_eval_environment() is None

    with eval_environment_prompt_catalog_scope("core"):
        assert active_prompt_eval_environment() == "core"
        assert active_eval_environment() is None

    assert active_prompt_eval_environment() is None
