"""Tests for eval environment ContextVar scoping helpers."""

from __future__ import annotations

import pytest

from agentflow_core.evals.context import (
    active_eval_environment,
    active_eval_tool_catalog,
    active_prompt_eval_environment,
    eval_environment_prompt_catalog_scope,
    eval_environment_scope,
    eval_environment_tool_catalog_scope,
    evaluation_prompt_active,
    guard_business_egress,
)
from agentflow_core.exceptions import ToolError


def test_eval_environment_tool_catalog_scope_is_exact_and_resets_after_exception() -> None:
    with eval_environment_scope("outer"):
        with pytest.raises(ValueError, match="boom"), eval_environment_tool_catalog_scope("generic"):
            assert active_eval_tool_catalog() == "generic"
            assert active_eval_environment() == "outer"
            raise ValueError("boom")
        assert active_eval_tool_catalog() is None
        assert active_eval_environment() == "outer"

    with eval_environment_tool_catalog_scope(None):
        assert active_eval_tool_catalog() is None


def test_eval_environment_prompt_catalog_scope_is_independent_and_resets() -> None:
    assert active_prompt_eval_environment() is None
    assert active_eval_environment() is None

    with eval_environment_prompt_catalog_scope("generic"):
        assert active_prompt_eval_environment() == "generic"
        assert evaluation_prompt_active() is True
        assert active_eval_environment() is None

    assert active_prompt_eval_environment() is None
    assert evaluation_prompt_active() is False


@pytest.mark.parametrize("environment", ["generic", None], ids=["candidate", "judge"])
def test_evaluation_prompt_builders_cannot_read_live_business_data(environment):
    with eval_environment_prompt_catalog_scope(environment, is_evaluation=True):
        with pytest.raises(ToolError) as exc:
            guard_business_egress(boundary="profile", operation="MeProfile")
        assert exc.value.error_type == "EVAL_ENVIRONMENT_EGRESS_BLOCKED"
    guard_business_egress(boundary="profile", operation="MeProfile")
