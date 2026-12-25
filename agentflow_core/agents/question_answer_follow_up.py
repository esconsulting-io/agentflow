"""After-turn follow-up for answers to non-blocking questions.

An answer that lands while a root turn is running reaches it through the
mid-turn delivery rail. An answer that lands after the turn ended wakes the
root agent once through the shared hidden-seed follow-up machinery, so it can
reconcile the answer against the assumption it stated. The answer transaction
always enqueues this follow-up; the follow-up decides, after any in-flight run
has finished, whether a turn already saw the answer.
"""

from __future__ import annotations

import hashlib

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agents.goal_background_run_guard import (
    GoalBackgroundRunInFlightError,
    ensure_goal_background_run_slot,
)
from agentflow_core.agents.nonblocking_questions import (
    QUESTION_ANSWER_FOLLOW_UP_TRIGGER_TYPE,
    get_nonblocking_question,
    nonblocking_question_answer_reached_a_turn,
    question_answer_follow_up_call_id,
    question_answer_follow_up_seed_part_id,
    render_question_answer_body,
)
from agentflow_core.agents.root_agent_follow_up_service import AgentFollowUpResult, trigger_agent_follow_up
from agentflow_core.batch.job_store import create_job
from agentflow_core.chat_runs.agent_chat_runtime import conversation_run_freshness, settle_conversation_run
from agentflow_core.context.tool_context import get_user_id
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.execution.model_policy_snapshot import RuntimeModelPolicyOverlay
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from agentflow_core.job_admission import JobMetadata
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_context import BudgetContext
from agentflow_core.security.redaction import error_payload_from_exception
from agentflow_core.settings.run_preferences import load_follow_up_memory_capabilities

logger = get_logger()

QUESTION_ANSWER_FOLLOW_UP_OPERATION = "question_answer_follow_up"
_TRIGGER_DISPLAY = "Question answered"


def question_answer_follow_up_job_id(request_id: str) -> str:
    """Deterministic batch job id for one answer's follow-up."""
    digest = hashlib.sha256(request_id.encode()).hexdigest()[:32]
    return f"question_answer_follow_up_{digest}"


async def enqueue_question_answer_follow_up_job(
    *,
    conversation_id: str,
    user_id: str,
    request_id: str,
    model_policy_overlay: RuntimeModelPolicyOverlay | None,
    runtime_scope_snapshot: RuntimeScopeSnapshot | None,
    budget_context: BudgetContext,
    session: AsyncSession,
) -> str:
    """Durably enqueue the long-running root-agent follow-up for one answer."""
    tenant_id = get_current_tenant()
    if not tenant_id:
        raise ValueError("Question answer follow-up job requires tenant context")
    job_id = question_answer_follow_up_job_id(request_id)
    metadata = JobMetadata(
        operation=QUESTION_ANSWER_FOLLOW_UP_OPERATION,
        config={"conversation_id": conversation_id, "request_id": request_id},
        budget_context=budget_context.model_dump(mode="json", by_alias=True),
        model_policy_overlay=model_policy_overlay,
        runtime_scope_snapshot=runtime_scope_snapshot,
    )
    try:
        await create_job(job_id, user_id, [], metadata, session=session)
    except Exception as exc:
        exc.add_note(f"Failed to enqueue question answer follow-up job {job_id} (operation={metadata.operation})")
        raise
    return job_id


async def trigger_question_answer_follow_up(*, conversation_id: str, request_id: str) -> AgentFollowUpResult | None:
    """Run one root follow-up turn for an answer no turn has seen yet.

    Adopts the root run the answer transaction opened under this follow-up's
    deterministic root call id (none exists when a root run was in flight at
    answer time, because that run takes the answer mid-turn). The follow-up turn
    settles that run under its root-turn lease; this function settles it only
    when no turn runs. Returns ``None`` when a turn already received the answer.
    Raises ``GoalBackgroundRunInFlightError``, leaving the run open, while
    another root run is active so the batch worker retries after it ends; any
    other failure before the turn settles the run as failed before propagating.
    """
    root_call_id = question_answer_follow_up_call_id(request_id)
    run = await ConversationService.get_run_by_root_call_id(root_call_id)
    if run is not None and run.status == "completed":
        # This follow-up already ran its turn; a retried or duplicated job must not wake the agent again.
        logger.info(
            "Question answer follow-up run already completed; no follow-up",
            event="nonblocking_question.follow_up_skipped",
            data={"request_id": request_id, "conversation_id": conversation_id, "run_id": run.id},
        )
        return None
    run_id = run.id if run is not None else None
    try:
        prompt = await _follow_up_prompt(conversation_id=conversation_id, request_id=request_id)
    except GoalBackgroundRunInFlightError:
        raise
    except Exception as exc:
        await settle_conversation_run(run_id=run_id, status="failed", error_info=error_payload_from_exception(exc))
        raise
    if prompt is None:
        await settle_conversation_run(run_id=run_id, status="completed")
        return None
    async with conversation_run_freshness(run_id):
        result = await trigger_agent_follow_up(
            conversation_id=conversation_id,
            prompt=prompt,
            seed_part_id=question_answer_follow_up_seed_part_id(request_id),
            trigger_type=QUESTION_ANSWER_FOLLOW_UP_TRIGGER_TYPE,
            trigger_display=_TRIGGER_DISPLAY,
            call_id_prefix="question_follow_up",
            root_call_id=root_call_id,
            # The ``question_answered`` system event is the one timeline marker
            # for this answer; the hidden seed stays model-visible only.
            extra_metadata={"question_request_id": request_id, "fully_hidden": True},
            run_on_incomplete_duplicate_seed=True,
            run_kwargs={
                "request_context": RuntimeContext(
                    agent_invocation_mode=AgentInvocationMode.DIRECT,
                    **await load_follow_up_memory_capabilities(conversation_id, get_user_id()),
                )
            },
            conversation_run_id=run_id,
        )
    if result.failed:
        raise RuntimeError(f"Question answer follow-up run failed for {request_id}: {result.error}")
    return result


async def fail_question_answer_follow_up_run(*, request_id: str, error: str) -> None:
    """Settle the follow-up run when the worker gives up retrying a busy conversation."""
    run = await ConversationService.get_run_by_root_call_id(question_answer_follow_up_call_id(request_id))
    if run is None:
        return
    await settle_conversation_run(
        run_id=run.id,
        status="failed",
        error_info={"error_type": "GoalBackgroundRunInFlightError", "error_message": error},
    )


async def _follow_up_prompt(*, conversation_id: str, request_id: str) -> str | None:
    """The answer prompt for a turn that has not seen it, or ``None`` when one already did."""
    record = await get_nonblocking_question(request_id)
    if record is None or record.conversation_id != conversation_id:
        raise ValueError(f"Non-blocking question {request_id!r} does not belong to conversation {conversation_id!r}")
    if record.status != "answered" or record.answers is None:
        raise ValueError(f"Non-blocking question {request_id!r} has no recorded answer")

    seed_part_id = question_answer_follow_up_seed_part_id(request_id)
    if await nonblocking_question_answer_reached_a_turn(request_id=request_id, follow_up_seed_part_id=seed_part_id):
        logger.info(
            "Question answer already reached a root turn; no follow-up",
            event="nonblocking_question.follow_up_skipped",
            data={"request_id": request_id, "conversation_id": conversation_id},
        )
        return None
    await ensure_goal_background_run_slot(
        conversation_id=conversation_id, root_call_id=question_answer_follow_up_call_id(request_id)
    )
    # Self-contained because Responses API chaining may send only the latest
    # user message rather than replaying the system-event part.
    return render_question_answer_body(record.questions, record.answers)


__all__ = [
    "QUESTION_ANSWER_FOLLOW_UP_OPERATION",
    "enqueue_question_answer_follow_up_job",
    "fail_question_answer_follow_up_run",
    "question_answer_follow_up_call_id",
    "question_answer_follow_up_job_id",
    "question_answer_follow_up_seed_part_id",
    "trigger_question_answer_follow_up",
]
