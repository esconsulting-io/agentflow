"""Background prompt guardrails for persisted chat turns: evaluate, then replace the visible answer on a block."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
import hashlib
import time
from typing import Any, cast

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.cancellation import cancel_call, wait_for_call_inactive
from agentflow_core.context.message_roles import INJECTED_CONTINUATION_KEY, MessageRole
from agentflow_core.database.base import AGENT_TEXT_PART_TYPE, is_user_visible_part
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.conversation_stream_notifications import notify_conversation_stream_changed
from agentflow_core.database.migration_models import (
    ConversationPart,
    active_parts_filter,
    visible_root_message_part_filter,
)
from agentflow_core.evals.context import eval_guardrails_enabled as active_eval_guardrails_enabled
from agentflow_core.execution.root_turn_authority import detached_root_turn
from agentflow_core.execution.scoped_runtime import (
    RuntimeModelPolicyOverlay,
    apply_runtime_model_policy_overlay,
)
from agentflow_core.execution_contract import TERMINAL_OUTCOME_BLOCKED
from agentflow_core.guardrails import evaluation_store
from agentflow_core.guardrails.constants import (
    GUARDRAIL_BLOCK_STATE,
    GuardrailEvaluationStatus,
)
from agentflow_core.guardrails.execution import (
    GuardrailEvaluation,
    GuardrailExecutionPlan,
    evaluate_guardrails,
    record_guardrail_run_evaluation,
    resolve_guardrail_execution_plan,
)
from agentflow_core.guardrails.parsing import (
    GUARDRAIL_DIALOGUE_MAX_MESSAGES,
    GUARDRAIL_DIALOGUE_MESSAGE_MAX_CHARS,
    guardrail_conversation_context,
)
from agentflow_core.guardrails.review import guardrail_replacement_metadata
from agentflow_core.guardrails.settlement import (
    PROMPT_BACKGROUND_EVALUATION_KEY,
    STALE_SETTLEMENT_AFTER,
    PromptGuardrailBlockOutcome,
    claim_block_application,
    finalize_unapplied_block,
    renew_block_application,
)
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.llm.tenant_resolver import tenant_model_resolver as get_tenant_llm_service
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_increment
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.async_tasks import bounded_gather, fire_and_forget
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope, write_scope

logger = get_logger()

_BLOCK_SETTLE_WAIT_SECONDS = 1.0
_BLOCK_SETTLE_POLL_INTERVAL_SECONDS = 0.05
_BLOCK_RETRY_INITIAL_DELAY_SECONDS = 0.05
_BLOCK_RETRY_MAX_DELAY_SECONDS = 0.5


@dataclass(frozen=True, slots=True)
class PromptGuardrailJob:
    tenant: str
    user_id: str
    agent_id: str | None
    conversation_id: str
    message_id: str
    root_call_id: str
    run_id: str | None
    user_text: str
    target_user_seq: int
    target_assistant_seq: int
    dialogue: tuple[dict[str, str], ...]
    model_policy_overlay: RuntimeModelPolicyOverlay | None = None
    # Compare variants beyond the first, as (root_call_id, target_assistant_seq).
    # Every variant answers the same user prompt, so one verdict governs all of
    # them: a block cancels and replaces each variant, not just the one whose
    # root_call_id owns the turn. Empty for single-completion turns.
    variant_targets: tuple[tuple[str, int], ...] = ()

    @property
    def all_targets(self) -> tuple[tuple[str, int], ...]:
        """Every (root_call_id, assistant_seq) this verdict applies to."""
        return ((self.root_call_id, self.target_assistant_seq), *self.variant_targets)


def _schedule_prompt_guardrails(
    job: PromptGuardrailJob,
    *,
    execution_plan: GuardrailExecutionPlan,
) -> None:
    """Launch prompt guardrail evaluation without gating the chat response."""
    if not job.user_text.strip():
        return
    # The evaluation and any block it applies outlive the turn, so they must not inherit its root-turn authority.
    with detached_root_turn():
        fire_and_forget(
            _run_prompt_guardrails(
                job,
                execution_plan=execution_plan,
            ),
            description=f"prompt-guardrails:{job.conversation_id}:{job.root_call_id}",
        )


async def prepare_prompt_guardrails(
    *,
    tenant: str,
    user_id: str,
    agent_id: str | None,
    conversation_id: str,
    message_id: str,
    root_call_id: str,
    run_id: str | None,
    user_text: str,
    target_user_seq: int,
    target_assistant_seq: int,
    model_policy_overlay: RuntimeModelPolicyOverlay | None = None,
    variant_targets: tuple[tuple[str, int], ...] = (),
    eval_guardrails_enabled: bool | None = None,
) -> GuardrailExecutionPlan:
    """Resolve one run plan, then launch only its background prompt checks."""
    enabled = eval_guardrails_enabled if eval_guardrails_enabled is not None else active_eval_guardrails_enabled()
    if enabled is False:
        return GuardrailExecutionPlan()

    turn = await resolve_prompt_guardrail_turn(
        await resolve_guardrail_execution_plan(agent_id),
        conversation_id=conversation_id,
        message_id=message_id,
        prior_history=(),
    )
    job = PromptGuardrailJob(
        tenant=tenant,
        user_id=user_id,
        agent_id=agent_id,
        conversation_id=conversation_id,
        message_id=message_id,
        root_call_id=root_call_id,
        run_id=run_id,
        user_text=user_text,
        target_user_seq=target_user_seq,
        target_assistant_seq=target_assistant_seq,
        dialogue=turn.dialogue,
        model_policy_overlay=model_policy_overlay,
        variant_targets=variant_targets,
    )
    _schedule_prompt_guardrails(
        job,
        execution_plan=turn.plan,
    )
    return turn.plan


@dataclass(frozen=True, slots=True)
class PromptGuardrailTurn:
    """An agent's guardrail plan narrowed to one input, and the prior dialogue its prompt guardrails see."""

    plan: GuardrailExecutionPlan
    dialogue: tuple[dict[str, str], ...]


async def resolve_prompt_guardrail_turn(
    plan: GuardrailExecutionPlan,
    *,
    conversation_id: str | None,
    message_id: str | None,
    prior_history: Sequence[Mapping[str, Any]],
    session: AsyncSession | None = None,
) -> PromptGuardrailTurn:
    """Narrow ``plan`` to one input by cadence and collect the dialogue its prompt guardrails see.

    The cadence ordinal counts the user's messages. An input with a persisted message (a chat message, a follow-up
    seed, or a delegation inside either) is counted in its conversation: the number of user-visible root user
    messages up to and including it, and at least 1. A follow-up seed and a delegated query are not user messages,
    so they share the number of the user message they continue. The dialogue is the user-visible root dialogue
    before that message. An input without a persisted message counts the user messages of ``prior_history``, its
    own history, plus one, and reads its dialogue there.
    """
    if conversation_id is None or message_id is None:
        user_message_number = 1 + sum(
            1
            for message in prior_history
            if message.get("role") in (MessageRole.USER, MessageRole.USER.value)
            and not message.get(INJECTED_CONTINUATION_KEY)
        )
        turn_plan = plan.for_turn(user_message_number=user_message_number)
        return PromptGuardrailTurn(
            plan=turn_plan,
            dialogue=guardrail_conversation_context(prior_history) if _reads_dialogue(turn_plan) else (),
        )
    if not plan.needs_user_message_number() and not _reads_dialogue(plan):
        return PromptGuardrailTurn(plan=plan, dialogue=())
    async with session_scope(await get_database(), session) as scoped:
        message_seq = await scoped.scalar(
            select(ConversationPart.seq).where(
                ConversationPart.id == message_id,
                ConversationPart.conversation_id == conversation_id,
                active_parts_filter(),
            )
        )
        if message_seq is None:
            raise RuntimeError(f"Prompt guardrail input {message_id!r} is not a message of {conversation_id!r}")
        turn_plan = plan
        if plan.needs_user_message_number():
            user_messages = (
                await scoped.execute(
                    select(func.count()).where(
                        ConversationPart.conversation_id == conversation_id,
                        ConversationPart.part_type == "user",
                        ConversationPart.seq <= message_seq,
                        *visible_root_message_part_filter(),
                    )
                )
            ).scalar_one()
            turn_plan = plan.for_turn(user_message_number=max(user_messages, 1))
        if not _reads_dialogue(turn_plan):
            return PromptGuardrailTurn(plan=turn_plan, dialogue=())
        rows = (
            await scoped.execute(
                select(
                    ConversationPart.part_type,
                    func.left(ConversationPart.content, GUARDRAIL_DIALOGUE_MESSAGE_MAX_CHARS),
                )
                .where(
                    ConversationPart.conversation_id == conversation_id,
                    ConversationPart.seq < message_seq,
                    *visible_root_message_part_filter(),
                )
                .order_by(ConversationPart.seq.desc())
                .limit(GUARDRAIL_DIALOGUE_MAX_MESSAGES)
            )
        ).all()
    return PromptGuardrailTurn(
        plan=turn_plan,
        dialogue=guardrail_conversation_context(
            [
                {"role": "user" if part_type == "user" else "assistant", "content": content}
                for part_type, content in reversed(rows)
            ]
        ),
    )


def _reads_dialogue(plan: GuardrailExecutionPlan) -> bool:
    return any(guardrail.uses_conversation_context for guardrail in (*plan.prompt_blocking, *plan.prompt_background))


async def _effective_guardrail_model_policy(job: PromptGuardrailJob) -> TenantModelPolicy | None:
    """Rehydrate tenant policy and apply the request-scoped availability snapshot."""
    if job.model_policy_overlay is None:
        return None
    tenant_policy = await get_tenant_llm_service().get_model_policy(job.tenant)
    return apply_runtime_model_policy_overlay(tenant_policy, job.model_policy_overlay)


async def _run_prompt_guardrails(
    job: PromptGuardrailJob,
    *,
    execution_plan: GuardrailExecutionPlan,
) -> None:
    async with tenant_context(job.tenant):
        guardrails = execution_plan.prompt_background
        active_guardrail_ids = tuple(guardrail.slug for guardrail in guardrails)
        if not active_guardrail_ids:
            return

        started = time.perf_counter()
        try:
            effective_policy = await _effective_guardrail_model_policy(job)
            evaluation = await evaluate_guardrails(
                job.user_text,
                guardrails,
                stage="prompt",
                tenant=job.tenant,
                conversation_id=job.conversation_id,
                root_call_id=job.root_call_id,
                model_policy=effective_policy,
                conversation_context=job.dialogue,
            )
        except Exception as exc:  # noqa: BLE001 - background guardrail failure must fail open
            safe_error_message = redact_text(str(exc), max_chars=512)
            safe_increment("prompt_guardrails.failed_open", tags=[f"error_type:{type(exc).__name__}"])
            await record_guardrail_run_evaluation(
                job.run_id,
                guardrails,
                stage="prompt",
                execution_mode="background",
                started_at=started,
                status=GuardrailEvaluationStatus.FAILED_OPEN,
                error_type=type(exc).__name__,
                error_message=safe_error_message,
            )
            logger.warning(
                "Prompt guardrail evaluation failed open for "
                f"conversation_id={job.conversation_id}: {safe_error_message}",
                event="prompt_guardrails.failed_open",
                data={
                    "conversation_id": job.conversation_id,
                    "root_call_id": job.root_call_id,
                    "guardrail_ids": list(active_guardrail_ids),
                    "error_type": type(exc).__name__,
                },
                exc_info=True,
            )
            return

        if evaluation.state != GUARDRAIL_BLOCK_STATE:
            await record_guardrail_run_evaluation(
                job.run_id,
                guardrails,
                stage="prompt",
                execution_mode="background",
                started_at=started,
                evaluation=evaluation,
            )
            return

        await record_guardrail_run_evaluation(
            job.run_id,
            guardrails,
            stage="prompt",
            execution_mode="background",
            started_at=started,
            evaluation=evaluation,
            status=GuardrailEvaluationStatus.BLOCK_PENDING,
        )
        _record_block_apply_transition(job, status=GuardrailEvaluationStatus.BLOCK_PENDING)
        error_type: str | None = None
        error_message: str | None = None
        try:
            outcome: PromptGuardrailBlockOutcome = await apply_prompt_guardrail_block(job, evaluation)
        except Exception as exc:  # noqa: BLE001 — persist a terminal apply failure for review
            logger.warning(
                "Applying the prompt guardrail block failed", event="guardrail.prompt_block_apply_failed", exc_info=True
            )
            outcome = GuardrailEvaluationStatus.BLOCKED_NOT_APPLIED
            error_type = type(exc).__name__
            error_message = redact_text(str(exc), max_chars=512)
        if outcome is not GuardrailEvaluationStatus.BLOCKED:
            await finalize_unapplied_block(
                job.run_id,
                outcome=outcome,
                error_type=error_type,
                error_message=error_message,
            )
        _record_block_apply_transition(job, status=outcome, error_type=error_type)


def _record_block_apply_transition(
    job: PromptGuardrailJob,
    *,
    status: GuardrailEvaluationStatus,
    error_type: str | None = None,
) -> None:
    safe_increment("prompt_guardrails.block_apply", tags=[f"status:{status}"])
    data = {
        "conversation_id": job.conversation_id,
        "root_call_id": job.root_call_id,
        "status": status,
    }
    if error_type is not None:
        data["error_type"] = error_type
    log = logger.warning if status is GuardrailEvaluationStatus.BLOCKED_NOT_APPLIED else logger.info
    log(
        f"Prompt guardrail block transition status={status} conversation_id={job.conversation_id}",
        event="prompt_guardrails.block_apply",
        data=data,
    )


async def apply_prompt_guardrail_block(
    job: PromptGuardrailJob,
    evaluation: GuardrailEvaluation,
) -> PromptGuardrailBlockOutcome:
    """Replace the current assistant output if this guardrail result is still current.

    Waiting for the cancelled answer to wind down stops at the stale settlement window, after which recovery would
    treat this worker as gone.
    """
    replacement_message = evaluation.replacement_message
    if evaluation.passed or replacement_message is None:
        raise ValueError("Only a failed evaluation with a replacement message can be applied as a block")
    if not await _target_is_latest_visible_user(job):
        return GuardrailEvaluationStatus.SUPERSEDED
    if not await claim_block_application(job.run_id):
        return GuardrailEvaluationStatus.SUPERSEDED

    deadline = time.monotonic() + STALE_SETTLEMENT_AFTER.total_seconds()
    retry_delay = _BLOCK_RETRY_INITIAL_DELAY_SECONDS
    while True:
        for target_root_call_id, _ in job.all_targets:
            await cancel_call(
                target_root_call_id,
                tenant=job.tenant,
                user_id=job.user_id,
                terminal_outcome=TERMINAL_OUTCOME_BLOCKED,
            )
        # The targets wind down in parallel, so waiting on them one at a time
        # would cost a whole settle window per compare variant.
        settlements = await bounded_gather(
            *(
                wait_for_call_inactive(
                    target_root_call_id,
                    timeout=_BLOCK_SETTLE_WAIT_SECONDS,
                    poll_interval=_BLOCK_SETTLE_POLL_INTERVAL_SECONDS,
                )
                for target_root_call_id, _ in job.all_targets
            )
        )
        if all(settlements):
            break
        if not await _target_is_latest_visible_user(job):
            return GuardrailEvaluationStatus.SUPERSEDED
        if not await renew_block_application(job.run_id):
            return GuardrailEvaluationStatus.SUPERSEDED
        if time.monotonic() >= deadline:
            raise TimeoutError("The blocked answer did not stop within the guardrail settlement window")
        await asyncio.sleep(retry_delay)
        retry_delay = min(retry_delay * 2, _BLOCK_RETRY_MAX_DELAY_SECONDS)

    if not await _target_is_latest_visible_user(job):
        return GuardrailEvaluationStatus.SUPERSEDED
    applied = await _replace_or_insert_blocked_assistant_part(job, evaluation, replacement_message)
    if applied:
        return GuardrailEvaluationStatus.BLOCKED
    if not await _target_is_latest_visible_user(job):
        return GuardrailEvaluationStatus.SUPERSEDED
    return GuardrailEvaluationStatus.BLOCKED_NOT_APPLIED


async def _target_is_latest_visible_user(job: PromptGuardrailJob, *, session: AsyncSession | None = None) -> bool:
    async with session_scope(await get_database(), session) as scoped:
        latest_user = await _latest_visible_user_row(scoped, job.conversation_id)
    return (
        latest_user is not None
        and cast(str, latest_user.id) == job.message_id
        and cast(int, latest_user.seq) == job.target_user_seq
    )


async def _replace_or_insert_blocked_assistant_part(
    job: PromptGuardrailJob,
    verdict: GuardrailEvaluation,
    replacement_message: str,
    *,
    session: AsyncSession | None = None,
) -> bool:
    """Apply the block to every target in one transaction, then notify the stream once it commits.

    A caller that passes ``session`` joins its open transaction and must notify the stream after it commits.
    """
    db = await get_database()
    now = utc_now_aware()

    async with write_scope(db, session) as scoped:
        lock_result = await scoped.execute(
            text("SELECT id FROM conversations WHERE id = :conversation_id FOR UPDATE"),
            {"conversation_id": job.conversation_id},
        )
        if lock_result.first() is None:
            return False

        latest_user = await _latest_visible_user_row(scoped, job.conversation_id)
        if latest_user is None:
            return False
        latest_user_id = cast(str, latest_user.id)
        latest_user_seq = cast(int, latest_user.seq)
        if latest_user_id != job.message_id or latest_user_seq != job.target_user_seq:
            return False

        # The applied status commits with the replacement, and only while this
        # worker still holds its claim: stale recovery may have settled it.
        if job.run_id is not None:
            applied = await evaluation_store.update_guardrail_evaluation_if_status(
                job.run_id,
                evaluation_key=PROMPT_BACKGROUND_EVALUATION_KEY,
                expected_status=GuardrailEvaluationStatus.BLOCK_APPLYING,
                evaluation_updates={"status": GuardrailEvaluationStatus.BLOCKED},
                session=scoped,
            )
            if applied is None:
                return False

        # One verdict, every variant. Compare variants all answer the same user
        # prompt, so a block that only replaced the turn-owning root would leave
        # the remaining variants on screen with unscreened content.
        for target_root_call_id, target_assistant_seq in job.all_targets:
            await _apply_block_to_target(
                scoped,
                job=job,
                verdict=verdict,
                replacement_message=replacement_message,
                target_root_call_id=target_root_call_id,
                target_assistant_seq=target_assistant_seq,
                now=now,
            )
        await _bump_conversation_for_visible_guardrail_block(scoped, job.conversation_id, now)

    if session is None:
        await _notify_guardrail_block_applied(job)
    return True


async def _notify_guardrail_block_applied(job: PromptGuardrailJob) -> None:
    try:
        await notify_conversation_stream_changed(job.conversation_id, tenant_id=job.tenant)
    except Exception as exc:  # noqa: BLE001 - background notification failure must not undo the applied block
        logger.warning(
            "Prompt guardrail block applied but stream notification failed for "
            f"conversation_id={job.conversation_id}: {redact_text(str(exc), max_chars=512)}",
            event="prompt_guardrails.notification_failed",
            data={
                "conversation_id": job.conversation_id,
                "root_call_id": job.root_call_id,
                "error_type": type(exc).__name__,
            },
            exc_info=True,
        )


async def _latest_visible_user_row(session: AsyncSession, conversation_id: str) -> ConversationPart | None:
    result = await session.execute(
        select(ConversationPart)
        .where(
            ConversationPart.conversation_id == conversation_id,
            ConversationPart.part_type == "user",
            *visible_root_message_part_filter(),
        )
        .order_by(ConversationPart.seq.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def _apply_block_to_target(
    session: AsyncSession,
    *,
    job: PromptGuardrailJob,
    verdict: GuardrailEvaluation,
    replacement_message: str,
    target_root_call_id: str,
    target_assistant_seq: int,
    now: datetime,
) -> None:
    """Replace one root execution's visible answer with the blocked message."""
    block_part_id = _blocked_part_id(target_root_call_id)
    assistant_parts = await _assistant_part_rows_for_root(session, job, target_root_call_id)
    visible_parts = [
        part
        for part in assistant_parts
        if is_user_visible_part(
            cast(str | None, part.part_type),
            parent_call_id=cast(str | None, part.parent_call_id),
            extra_metadata=cast(dict[str, Any] | None, part.extra_metadata),
        )
    ]
    if visible_parts:
        block_part = visible_parts[0]
    elif assistant_parts:
        block_part = assistant_parts[0]
    else:
        seq = await _next_available_part_seq(
            session,
            conversation_id=job.conversation_id,
            minimum_seq=target_assistant_seq,
        )
        block_part = ConversationPart(
            id=block_part_id,
            conversation_id=job.conversation_id,
            part_type=AGENT_TEXT_PART_TYPE,
            seq=seq,
            content=replacement_message,
            call_id=target_root_call_id,
            parent_call_id=None,
            root_call_id=target_root_call_id,
            status="completed",
            started_at=now,
            completed_at=now,
            display_metadata={},
            extra_metadata={},
        )
        session.add(block_part)
        assistant_parts = [block_part]

    block_part_row_id = cast(str, block_part.id)
    _apply_blocked_assistant_row(block_part, verdict, replacement_message, now)
    for part in assistant_parts:
        if cast(str, part.id) != block_part_row_id:
            _hide_assistant_row(part, block_part_id=block_part_row_id, verdict=verdict, now=now)


async def _assistant_part_rows_for_root(
    session: AsyncSession, job: PromptGuardrailJob, root_call_id: str
) -> list[ConversationPart]:
    result = await session.execute(
        select(ConversationPart)
        .where(
            active_parts_filter(),
            ConversationPart.conversation_id == job.conversation_id,
            ConversationPart.part_type == AGENT_TEXT_PART_TYPE,
            ConversationPart.parent_call_id.is_(None),
            ConversationPart.root_call_id == root_call_id,
        )
        .order_by(ConversationPart.seq, ConversationPart.id)
        .with_for_update()
    )
    return list(result.scalars().all())


async def _next_available_part_seq(session: AsyncSession, *, conversation_id: str, minimum_seq: int) -> int:
    result = await session.execute(
        select(func.coalesce(func.max(ConversationPart.seq), minimum_seq - 1) + 1).where(
            ConversationPart.conversation_id == conversation_id,
            ConversationPart.seq >= minimum_seq,
        )
    )
    return int(result.scalar_one())


def _apply_blocked_assistant_row(
    part: ConversationPart,
    verdict: GuardrailEvaluation,
    replacement_message: str,
    now: datetime,
) -> None:
    row = cast(Any, part)
    row.content = replacement_message
    row.status = "completed"
    row.completed_at = now
    row.extra_metadata = _blocked_assistant_metadata(verdict)


def _hide_assistant_row(
    part: ConversationPart,
    *,
    block_part_id: str,
    verdict: GuardrailEvaluation,
    now: datetime,
) -> None:
    metadata = dict(cast(dict[str, Any], part.extra_metadata))
    metadata.update(
        {
            **guardrail_replacement_metadata(verdict, blocked=True),
            "ui_hidden": True,
            "guardrail_replaced_by": block_part_id,
            "stream_state": "completed",
            "partial": False,
        }
    )
    row = cast(Any, part)
    row.status = "completed"
    row.completed_at = now
    row.extra_metadata = metadata


async def _bump_conversation_for_visible_guardrail_block(
    session: AsyncSession,
    conversation_id: str,
    now: datetime,
) -> None:
    await session.execute(
        text(
            "UPDATE conversations "
            "SET updated_at = GREATEST(COALESCE(updated_at, 'epoch'::timestamptz), :now), "
            "    last_message_at = GREATEST(COALESCE(last_message_at, 'epoch'::timestamptz), :now), "
            "    replay_version = replay_version + 1, "
            "    structural_version = structural_version + 1 "
            "WHERE id = :conversation_id"
        ),
        {"now": now, "conversation_id": conversation_id},
    )


def _blocked_assistant_metadata(verdict: GuardrailEvaluation) -> dict[str, Any]:
    return {
        **guardrail_replacement_metadata(verdict, blocked=True),
        "content_type": "text",
        "stream_state": "completed",
        "partial": False,
        "trace_transcript": True,
        "trace_phase_name": "text_output",
    }


def _blocked_part_id(root_call_id: str) -> str:
    digest = hashlib.sha256(root_call_id.encode("utf-8")).hexdigest()[:24]
    return f"guardrail_block_{digest}"
