"""Run names are optional human labels, bounded and validated before queueing."""

from pydantic import ValidationError
import pytest

from agentflow_core.app.endpoints.evals import EvaluationRunCreateRequest


@pytest.mark.parametrize("name", ["", " \t\n", "a" * 161, 42])
def test_run_names_reject_empty_overlong_and_non_string_labels(name):
    with pytest.raises(ValidationError, match="name"):
        EvaluationRunCreateRequest(
            name=name,
            question_set_ids=["questions"],
            agent_id="agent",
            candidates=[{"model_id": "openai/gpt-5.4-mini", "reasoning": {"mode": "omitted"}}],
        )
