from __future__ import annotations

import json
from pathlib import Path

from agentflow_core.content_sources.registry import LoadedExtension, extension_registry
from agentflow_core.evals.datasets import EvaluationQuestionInput, QuestionTurn
from agentflow_core.evals.environment_registry import eval_environment_registry
from agentflow_core.evals.question_sets import find_packaged_question_set, packaged_question_set_count
from agentflow_core.extensions import AgentFlowExtension, EvaluationQuestionSetContribution


def test_extension_question_set_is_shared_and_keeps_its_environment(tmp_path: Path) -> None:
    content_root = tmp_path / "content"
    question_set_dir = content_root / "eval_question_sets"
    question_set_dir.mkdir(parents=True)
    scenario_file = question_set_dir / "checks.json"
    scenario_file.write_text(
        json.dumps(
            [
                {
                    "id": "check-1",
                    "source_conversation_id": "source-1",
                    "turns": [
                        {
                            "user_message": "What is 2 + 2?",
                            "reference_response": "4",
                        }
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )
    extension = AgentFlowExtension(
        id="customer-evals",
        version="1.0.0",
        content_root=content_root.resolve(),
        evaluation_question_sets=(
            EvaluationQuestionSetContribution(
                id="basic_checks",
                name="Basic checks",
                scenario_file=scenario_file.resolve(),
                eval_environment="demo",
            ),
        ),
    )
    extension_snapshot = extension_registry.snapshot()
    environment_snapshot = eval_environment_registry.snapshot()
    before_count = packaged_question_set_count()
    try:
        extension_registry.register(LoadedExtension(module_name="customer_evals", descriptor=extension))

        question_set = find_packaged_question_set("packaged:extension:customer-evals:basic_checks")

        assert question_set is not None
        assert question_set.name == "Basic checks"
        assert question_set.eval_environment == "demo"
        assert question_set.questions == (
            EvaluationQuestionInput(
                scenario_id="check-1", turns=[QuestionTurn(question="What is 2 + 2?", expected_answer="4")]
            ),
        )
        assert packaged_question_set_count() == before_count + 1
    finally:
        extension_registry.restore(extension_snapshot)
        eval_environment_registry.restore(environment_snapshot)
