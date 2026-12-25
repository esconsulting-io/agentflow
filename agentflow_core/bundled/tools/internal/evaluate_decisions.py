"""Native predictions use the same durable service as standalone workflow steps."""

from typing import Annotated, Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BeforeValidator, Field

from agentflow_core import ToolRuntimeContext
from agentflow_core.context.tool_context import current_auth_principal, get_auth_principal
from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.decisions.jobs import submit_decisions
from agentflow_core.decisions.models import (
    ChoiceQuestion,
    DecisionItem,
    DecisionModel,
    DecisionSubmission,
    PredicateQuestion,
    ScoreQuestion,
    Text,
)
from agentflow_core.decorators.tool import tool


class ProbabilityQuestion(DecisionModel):
    type: Literal["probability"]
    instructions: Text


def _read_saved_question(value: object) -> object:
    # A background tool job can carry arguments validated before the tool schema changed.
    if isinstance(value, dict) and value.get("type") == "noul":
        return {**value, "type": "probability"}
    return value


ToolDecisionQuestion = Annotated[
    ProbabilityQuestion | ChoiceQuestion | ScoreQuestion,
    Field(discriminator="type"),
    BeforeValidator(_read_saved_question),
]


@tool(
    auth="service",
    supports_async=True,
    side_effects="idempotent",
    cache="never",
    label="Evaluate Decisions",
    icon="keyword-tag",
)
async def evaluate_decisions(
    items: list[DecisionItem],
    questions: dict[str, ToolDecisionQuestion],
    model: str | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> dict:
    """Predict named probabilities, choices or rubric scores for a batch of text states.

    Each item needs a unique id and state. Questions have type probability (chance the statement is true), choice
    (instructions plus named criteria), or score (instructions plus an ordered criteria list).
    Model must be an enabled decision model, or omitted to use the workspace decision default.
    Failures/refusals are not negative answers. A prediction does not authorize any subsequent action.
    Set blocking=false to run in the background and retrieve the result through the normal async tool flow.
    """
    principal = get_auth_principal()
    if (
        principal is None
        or runtime.identity.tenant_id != principal.tenant_name
        or runtime.identity.user_id != principal.user_id
    ):
        raise ValueError("Decision tool runtime must match its authenticated owner")
    principal = principal.model_copy(update={"runtime_budget_context": runtime.budget_context})
    token = current_auth_principal.set(principal)
    try:
        response = await submit_decisions(
            DecisionSubmission(
                request_id=str(
                    uuid5(
                        NAMESPACE_URL,
                        f"decision-tool:{runtime.identity.agent_id}:{runtime.conversation.conversation_id}:{runtime.execution.call_id}",
                    )
                ),
                items=items,
                questions={
                    name: PredicateQuestion(type="noul", instructions=question.instructions)
                    if isinstance(question, ProbabilityQuestion)
                    else question
                    for name, question in questions.items()
                },
                model=model,
                blocking=True,
            ),
            principal,
            usage_context=LLMUsageContext(
                agent_id=runtime.identity.agent_id,
                conversation_id=runtime.conversation.conversation_id,
                call_id=runtime.execution.call_id,
                parent_call_id=runtime.execution.parent_call_id,
                root_call_id=runtime.execution.root_call_id,
                budget_context=runtime.budget_context,
            ),
            cancellation_token=runtime.cancellation_token,
        )
        result = response.model_dump(mode="json")
        for question in result["questions"].values():
            if question["type"] == "noul":
                question["type"] = "probability"
        for item in result["results"]:
            for answer in item["answers"].values():
                if answer["type"] == "noul":
                    answer["type"] = "probability"
                    answer["probability"] = answer.pop("noul")
        return result
    finally:
        current_auth_principal.reset(token)
