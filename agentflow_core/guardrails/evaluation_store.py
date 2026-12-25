"""Persist guardrail evaluations on the run whose writer owns the transaction."""

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.base import ConversationRunData
from agentflow_core.database.connection import get_database, require_canonical_tenant_session
from agentflow_core.execution.run_writes import conversation_run_store
from agentflow_core.guardrails.constants import GuardrailEvaluationStatus
from agentflow_core.utils.json_types import JsonObject, json_object_arg


async def record_run_guardrail_evaluation(
    run_id: str,
    evaluation_key: str,
    payload: JsonObject,
) -> None:
    """Atomically persist one guardrail outcome without losing peer audits."""
    if not evaluation_key or evaluation_key != evaluation_key.strip():
        raise ValueError("evaluation_key must be a non-empty canonical string")
    await conversation_run_store(await get_database()).record_conversation_run_guardrail_evaluation(
        run_id,
        evaluation_key,
        json_object_arg(payload, "payload"),
    )


async def update_guardrail_evaluation_if_status(
    run_id: str,
    *,
    evaluation_key: str,
    expected_status: GuardrailEvaluationStatus,
    evaluation_updates: JsonObject,
    expected_record: JsonObject | None = None,
    session: AsyncSession | None = None,
) -> ConversationRunData | None:
    """Atomically merge a transition into one keyed guardrail evaluation when its durable state matches."""
    updates = json_object_arg(evaluation_updates, "evaluation_updates")
    if session is not None:
        await require_canonical_tenant_session(session)
    return await conversation_run_store(await get_database()).update_conversation_run_guardrail_evaluation_if_status(
        run_id,
        evaluation_key=evaluation_key,
        expected_status=expected_status,
        evaluation_updates=updates,
        expected_record=expected_record,
        session=session,
    )
