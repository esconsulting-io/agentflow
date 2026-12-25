"""The default evaluation judge follows the same reasoning policy as an ordinary agent turn."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.app.endpoints import evals
from agentflow_core.llm.model_registry import get_model_spec
from agentflow_core.llm.reasoning import ReasoningConfig, resolve_reasoning
from tests.fixtures.principals import authenticated_principal_fixture


@pytest.mark.parametrize(
    ("model", "stored", "expected", "effort"),
    [
        ("openai/gpt-5.4-mini", None, ReasoningConfig(mode="enabled"), "low"),
        ("openrouter/openai/gpt-5.4-mini", None, ReasoningConfig(mode="enabled"), "medium"),
        ("openrouter/anthropic/claude-sonnet-4.6", None, ReasoningConfig(mode="enabled"), "medium"),
        ("openrouter/openai/gpt-5.4-mini", {"mode": "omitted"}, ReasoningConfig(), None),
        (
            "openrouter/openai/gpt-5.4-mini",
            {"mode": "effort", "effort": "high"},
            ReasoningConfig(mode="effort", effort="high"),
            "high",
        ),
    ],
)
async def test_default_judge_resolves_catalog_effort_and_preserves_explicit_intent(
    monkeypatch, model, stored, expected, effort
):
    judge = SimpleNamespace(_db_agent_id="judge", config=SimpleNamespace(llm_config={"model": model}))
    if stored is not None:
        judge.config.llm_config["reasoning"] = stored
    registry = SimpleNamespace(get_agent_by_name=AsyncMock(return_value=judge))
    monkeypatch.setattr(evals, "get_agent_registry", lambda: registry)
    principal = authenticated_principal_fixture(user_id="eval-default", tenant_name="test")
    judge_id, config = await evals.evaluation_judge_config(None, principal=principal)
    assert judge_id == "judge"
    assert config.model_id == model
    assert config.reasoning == expected
    assert resolve_reasoning(config.reasoning, get_model_spec(model)).effective_effort == effort
