"""The deterministic maximum-response-length evaluator, as response guardrail evaluation runs it."""

from __future__ import annotations

import pytest

from framework.guardrails.constants import MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID
from framework.guardrails.definitions import get_guardrail_definition
from framework.guardrails.execution import GuardrailRuntime, evaluate_guardrails

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_maximum_response_length_counts_unicode_code_points() -> None:
    """Fails when the limit counts bytes or UTF-16 units instead of characters, or its feedback and replacement are
    not the ones a repair and a replacement use."""
    definition = get_guardrail_definition(MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID)
    assert definition is not None
    guardrail = GuardrailRuntime(
        slug=MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
        stage="response",
        execution_mode="blocking",
        evaluator_type="deterministic",
        cadence="every_turn",
        policy=None,
        model=None,
        config={"max_characters": 3},
        replacement_message="Response too long.",
        deterministic_evaluator=definition.deterministic_evaluator,
    )

    async def evaluate(content: str):
        return await evaluate_guardrails(
            content,
            (guardrail,),
            stage="response",
            tenant=None,
            conversation_id=None,
            root_call_id=None,
            model_policy=None,
            conversation_context=(),
        )

    assert (await evaluate("a😀b")).passed is True
    result = await evaluate("a😀bc")
    assert result.passed is False
    assert result.triggered_guardrail_ids == (MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,)
    assert result.feedback == ("The response is 4 characters; revise it to at most 3 characters.",)
    assert result.replacement_message == "Response too long."
