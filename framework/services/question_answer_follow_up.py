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

from framework.batch.job_store import JobMetadata, create_job
from framework.database.connection import get_current_tenant
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.services.goal_background_run_guard import ensure_goal_background_run_slot
from framework.services.nonblocking_questions import (
    get_nonblocking_question,
    nonblocking_question_answer_reached_a_turn,
    render_question_answer_body,
)
from framework.services.root_agent_follow_up_service import AgentFollowUpResult, trigger_agent_follow_up

logger = get_logger()

QUESTION_ANSWER_FOLLOW_UP_OPERATION = "question_answer_follow_up"
_TRIGGER_TYPE = "question_answer_follow_up"
_TRIGGER_DISPLAY = "Question answered"


def _digest(request_id: str) -> str:
    return hashlib.sha256(request_id.encode()).hexdigest()[:32]


def question_answer_follow_up_seed_part_id(request_id: str) -> str:
    """Deterministic hidden user-part id for one answer's follow-up."""
    return f"msg_question_answer_{_digest(request_id)}"


def question_answer_follow_up_call_id(request_id: str) -> str:
    """Deterministic root call id for one answer's follow-up run."""
    return f"question_follow_up_{_digest(request_id)}"


def question_answer_follow_up_job_id(request_id: str) -> str:
    """Deterministic batch job id for one answer's follow-up."""
    return f"question_answer_follow_up_{_digest(request_id)}"


async def enqueue_question_answer_follow_up_job(*, conversation_id: str, user_id: str, request_id: str) -> str:
    """Durably enqueue the long-running root-agent follow-up for one answer."""
    tenant_id = get_current_tenant()
    if not tenant_id:
        raise ValueError("Question answer follow-up job requires tenant context")
    job_id = question_answer_follow_up_job_id(request_id)
    metadata = JobMetadata(
        operation=QUESTION_ANSWER_FOLLOW_UP_OPERATION,
        tenant_id=tenant_id,
        config={"conversation_id": conversation_id, "request_id": request_id},
    )
    try:
        await create_job(job_id, user_id, [], metadata)
    except Exception as exc:
        logger.error(
            f"Failed to enqueue question answer follow-up job {job_id}: {redact_text(str(exc))}",
            exc_info=True,
            data={"job_id": job_id, "operation": metadata.operation},
        )
        raise
    return job_id


async def trigger_question_answer_follow_up(*, conversation_id: str, request_id: str) -> AgentFollowUpResult | None:
    """Run one root follow-up turn for an answer no turn has seen yet.

    Returns ``None`` when a turn already received the answer. Raises
    ``GoalBackgroundRunInFlightError`` while another root run is active so the
    batch worker retries after it ends; that run may still deliver the answer
    mid-turn, in which case the retry stands down.
    """
    record = await get_nonblocking_question(request_id)
    if record is None or record.conversation_id != conversation_id:
        raise ValueError(f"Non-blocking question {request_id!r} does not belong to conversation {conversation_id!r}")
    if record.status != "answered" or record.answers is None:
        raise ValueError(f"Non-blocking question {request_id!r} has no recorded answer")

    seed_part_id = question_answer_follow_up_seed_part_id(request_id)
    root_call_id = question_answer_follow_up_call_id(request_id)
    if await nonblocking_question_answer_reached_a_turn(request_id=request_id, follow_up_seed_part_id=seed_part_id):
        logger.info(
            "Question answer already reached a root turn; no follow-up",
            event="nonblocking_question.follow_up_skipped",
            data={"request_id": request_id, "conversation_id": conversation_id},
        )
        return None
    await ensure_goal_background_run_slot(conversation_id=conversation_id, root_call_id=root_call_id)

    # Self-contained because Responses API chaining may send only the latest
    # user message rather than replaying the system-event part.
    prompt = render_question_answer_body(record.questions, record.answers)
    result = await trigger_agent_follow_up(
        conversation_id=conversation_id,
        prompt=prompt,
        seed_part_id=seed_part_id,
        trigger_type=_TRIGGER_TYPE,
        trigger_display=_TRIGGER_DISPLAY,
        call_id_prefix="question_follow_up",
        root_call_id=root_call_id,
        extra_metadata={"question_request_id": request_id},
        run_on_incomplete_duplicate_seed=True,
        run_kwargs={"request_context": RuntimeContext(agent_invocation_mode=AgentInvocationMode.DIRECT)},
    )
    if result.failed:
        raise RuntimeError(f"Question answer follow-up run failed for {request_id}: {result.error}")
    return result


__all__ = [
    "QUESTION_ANSWER_FOLLOW_UP_OPERATION",
    "enqueue_question_answer_follow_up_job",
    "question_answer_follow_up_call_id",
    "question_answer_follow_up_job_id",
    "question_answer_follow_up_seed_part_id",
    "trigger_question_answer_follow_up",
]
