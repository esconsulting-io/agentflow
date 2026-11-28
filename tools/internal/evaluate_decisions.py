"""Native predictions use the same durable service as standalone workflow steps."""

from uuid import NAMESPACE_URL, uuid5

from framework import ToolRuntimeContext
from framework.context.tool_context import current_auth_principal, get_auth_principal
from framework.decisions.jobs import submit_decisions
from framework.decisions.models import DecisionItem, DecisionQuestion, DecisionSubmission
from framework.decorators.tool import tool
from framework.observability.usage_context import LLMUsageContext


@tool(auth="service", supports_async=True, cache="never", label="Evaluate Decisions", icon="keyword-tag")
async def evaluate_decisions(
    items: list[DecisionItem],
    questions: dict[str, DecisionQuestion],
    model: str | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> dict:
    """Predict named probabilities, choices or rubric scores for a batch of text states.

    Each item needs a unique id and state. Questions have type noul (probability of true), choice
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
                questions=questions,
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
        return response.model_dump(mode="json")
    finally:
        current_auth_principal.reset(token)
