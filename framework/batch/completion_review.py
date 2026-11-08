"""Claim-fenced parent-review transitions for background sub-agent jobs."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from typing import Any, cast

import sqlalchemy as sa
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from framework.batch.completion_review_models import (
    REVIEW_METADATA_KEY,
    REVIEW_TIMEOUT_SECONDS,
    CompletionReviewError,
    CompletionReviewNotReady,
    CompletionReviewStaleDecision,
    CompletionReviewState,
    CompletionReviewTimeoutError,
    ReviewCaller,
    ReviewDecision,
)
from framework.batch.job_store import (
    ASYNC_JOB_RUNNING_STATUSES,
    BatchJobOwnership,
    has_unfinished_children_in_session,
    lock_processing_claim_in_session,
)
from framework.database.base import ConversationPartData
from framework.database.connection import get_database
from framework.database.migration_models import BatchJob, ConversationPart
from framework.execution.delegation_events import DelegationParked, DelegationResumeState
from framework.utils.datetime_utils import utc_now_aware

_CONTINUATION_KEY = "native_continuation"
_CONTINUATION_KIND = "completion_review"


def _state(metadata: dict[str, Any]) -> CompletionReviewState:
    value = metadata.get(REVIEW_METADATA_KEY)
    if value is None:
        raise CompletionReviewError("Task completion review has not been initialized")
    return CompletionReviewState.model_validate_json(json.dumps(value))


def _review_slot(config: dict[str, Any]) -> dict[str, Any]:
    slot = config.get(_CONTINUATION_KEY)
    if not isinstance(slot, dict) or slot.get("kind") != _CONTINUATION_KIND:
        raise CompletionReviewError("Review task has no native continuation slot")
    return slot


async def _locked_job(session: AsyncSession, job_id: str) -> RowMapping:
    row = (
        (
            await session.execute(
                sa.text(
                    "SELECT jobs.status, jobs.created_by_user_id, jobs.metadata, conversations.scope_partition_key "
                    "FROM batch_jobs jobs JOIN conversations ON conversations.id="
                    "jobs.metadata->'config'->>'conversation_id' WHERE jobs.id=:job_id FOR UPDATE OF jobs"
                ),
                {"job_id": job_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise CompletionReviewError("Review task not found")
    metadata = row["metadata"]
    if metadata.get("operation") != "sub_agent_async" or metadata["config"].get("completion_mode") != "parent_review":
        raise CompletionReviewError("Task does not require parent completion review")
    return row


def _authorize(row: RowMapping, caller: ReviewCaller) -> None:
    metadata, config = row["metadata"], row["metadata"]["config"]
    depth = config.get("depth")
    if (
        row["created_by_user_id"] != caller.user_id
        or metadata.get("tenant_id") != caller.tenant_id
        or config.get("agent_id") != caller.agent_id
        or config.get("conversation_id") != caller.conversation_id
        or row["scope_partition_key"] != caller.scope_partition_key
        or type(depth) is not int
        or depth < 1
        or (depth == 1 and caller.calling_agent_call_id != caller.root_call_id)
        or (
            depth > 1
            and (
                caller.calling_agent_call_id != config.get("parent_call_id")
                or caller.root_call_id != config.get("root_call_id")
            )
        )
    ):
        raise CompletionReviewError("Review task does not belong to this caller scope")


def _require_live(row: RowMapping, state: CompletionReviewState, now: datetime) -> None:
    if row["status"] not in ASYNC_JOB_RUNNING_STATUSES:
        raise CompletionReviewError(f"Review task is already {row['status']}")
    if now.tzinfo is None:
        raise CompletionReviewError("Review transition requires an aware timestamp")
    if now >= min(state.review_deadline or state.execution_deadline, state.execution_deadline):
        raise CompletionReviewTimeoutError("Completion review deadline has expired")


async def _store(session: AsyncSession, job_id: str, metadata: dict[str, Any]) -> None:
    await session.execute(
        sa.text("UPDATE batch_jobs SET metadata=CAST(:metadata AS jsonb) WHERE id=:job_id"),
        {"job_id": job_id, "metadata": json.dumps(metadata)},
    )


async def initialize_review_in_session(
    session: AsyncSession, ownership: BatchJobOwnership, *, execution_deadline: datetime
) -> CompletionReviewState:
    await lock_processing_claim_in_session(session, ownership)
    row = await _locked_job(session, ownership.job_id)
    metadata, config = row["metadata"], row["metadata"]["config"]
    existing = metadata.get(REVIEW_METADATA_KEY)
    if existing is not None:
        state = _state(metadata)
        _review_slot(config)
        ownership.native_review_registered.set()
        return state
    if execution_deadline.tzinfo is None:
        raise CompletionReviewError("Original execution deadline must be timezone-aware")
    input_revision = await session.scalar(
        sa.select(sa.func.count())
        .select_from(ConversationPart)
        .where(
            ConversationPart.conversation_id == config["conversation_id"],
            ConversationPart.parent_call_id == config["tool_call_id"],
            ConversationPart.root_call_id == config["root_call_id"],
            ConversationPart.part_type == "user",
            ConversationPart.replaced_at.is_(None),
            ConversationPart.extra_metadata["injected"].astext == "true",
        )
    )
    state = CompletionReviewState(
        version=1, phase="working", execution_deadline=execution_deadline, input_revision=input_revision or 0
    )
    metadata = {**metadata, REVIEW_METADATA_KEY: state.model_dump(mode="json")}
    config = {
        **config,
        _CONTINUATION_KEY: {
            "kind": _CONTINUATION_KIND,
            "state": "active",
            "turn_budget_checkpoint": None,
            "resume_part_id": None,
        },
    }
    metadata["config"] = config
    await _store(session, ownership.job_id, metadata)
    ownership.native_review_registered.set()
    return state


async def initialize_review(ownership: BatchJobOwnership, *, execution_deadline: datetime) -> CompletionReviewState:
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        return await initialize_review_in_session(session, ownership, execution_deadline=execution_deadline)


async def start_review_attempt(
    ownership: BatchJobOwnership, *, timeout_seconds: float
) -> tuple[DelegationResumeState | None, float]:
    """Initialize the immutable clock once or recover the same native continuation."""
    if timeout_seconds <= 0:
        raise ValueError("Completion-review execution timeout must be positive")
    if ownership.has_native_completion_review:
        resume = await prepare_review_resume(ownership)
        state = await load_review_state(ownership)
    else:
        resume = None
        state = await initialize_review(
            ownership, execution_deadline=utc_now_aware() + timedelta(seconds=timeout_seconds)
        )
    remaining = max(state.execution_deadline.timestamp() - utc_now_aware().timestamp(), 0)
    if remaining == 0:
        raise CompletionReviewTimeoutError("Original completion-review execution deadline has expired")
    return resume, remaining


async def load_review_state(ownership: BatchJobOwnership) -> CompletionReviewState:
    db = await get_database()
    async with db.async_session_factory() as session:
        await lock_processing_claim_in_session(session, ownership)
        row = await _locked_job(session, ownership.job_id)
        return _state(row["metadata"])


async def save_turn_budget_checkpoint(ownership: BatchJobOwnership, checkpoint: dict[str, int | bool]) -> None:
    from framework.agents._models import _RunState

    _RunState.parse_turn_budget_checkpoint(checkpoint)
    await lock_processing_claim_in_session_scope(ownership, checkpoint)


async def lock_processing_claim_in_session_scope(
    ownership: BatchJobOwnership, checkpoint: dict[str, int | bool]
) -> None:
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await lock_processing_claim_in_session(session, ownership)
        row = await _locked_job(session, ownership.job_id)
        config = row["metadata"]["config"]
        slot = _review_slot(config)
        if slot.get("state") not in {"active", "parked", "ready"}:
            raise CompletionReviewError("Native completion-review continuation is not active")
        slot = {**slot, "turn_budget_checkpoint": checkpoint}
        metadata = {**row["metadata"], "config": {**config, _CONTINUATION_KEY: slot}}
        await _store(session, ownership.job_id, metadata)


async def prepare_review_resume(ownership: BatchJobOwnership) -> DelegationResumeState:
    from framework.agents._models import _RunState

    db = await get_database()
    error: CompletionReviewTimeoutError | None = None
    async with db.async_session_factory() as session, session.begin():
        await lock_processing_claim_in_session(session, ownership)
        row = await _locked_job(session, ownership.job_id)
        metadata, config = row["metadata"], row["metadata"]["config"]
        state = _state(metadata)
        slot = _review_slot(config)
        if state.phase == "expired" or utc_now_aware() >= state.execution_deadline:
            if state.review_deadline is not None:
                state = state.model_copy(update={"phase": "expired"})
                await _store(
                    session, ownership.job_id, {**metadata, REVIEW_METADATA_KEY: state.model_dump(mode="json")}
                )
            error = CompletionReviewTimeoutError("Original completion-review execution deadline has expired")
        elif state.phase == "awaiting_review":
            deadline = min(state.review_deadline or state.execution_deadline, state.execution_deadline)
            if utc_now_aware() >= deadline:
                state = state.model_copy(update={"phase": "expired"})
                await _store(
                    session, ownership.job_id, {**metadata, REVIEW_METADATA_KEY: state.model_dump(mode="json")}
                )
                error = CompletionReviewTimeoutError("Completion review timed out without parent acceptance")
            else:
                raise DelegationParked(ownership.job_id, continuation_kind="completion_review")
        elif slot.get("state") not in {"active", "parked", "ready"}:
            raise CompletionReviewError("Native completion-review continuation cannot resume")
        else:
            checkpoint = slot.get("turn_budget_checkpoint")
            event_slot = config.get("event_wait")
            if checkpoint is None and isinstance(event_slot, dict):
                checkpoint = event_slot.get("turn_budget_checkpoint")
            if not isinstance(checkpoint, dict):
                raise CompletionReviewError("Native completion-review resume has no turn-budget checkpoint")
            _RunState.parse_turn_budget_checkpoint(checkpoint)
            part_id = slot.get("resume_part_id")
            if part_id is not None:
                part = await session.scalar(
                    sa.select(ConversationPart.id).where(
                        ConversationPart.id == part_id,
                        ConversationPart.conversation_id == config["conversation_id"],
                        ConversationPart.parent_call_id == config["tool_call_id"],
                        ConversationPart.root_call_id == config["root_call_id"],
                        ConversationPart.part_type == "user",
                        ConversationPart.extra_metadata["injected"].astext == "true",
                        ConversationPart.replaced_at.is_(None),
                    )
                )
                if part != part_id:
                    raise CompletionReviewError("Review continuation input is not the exact persisted task input")
            slot = {**slot, "state": "active", "resume_part_id": None}
            await _store(session, ownership.job_id, {**metadata, "config": {**config, _CONTINUATION_KEY: slot}})
            ownership.native_review_registered.set()
            return DelegationResumeState(
                ownership.job_id,
                ownership.token,
                ownership.generation,
                checkpoint,
                continuation_part_id=part_id,
            )
    if error is not None:
        raise error
    raise CompletionReviewError("Review continuation did not reach a resumable state")


async def queue_drained_review_continuation(ownership: BatchJobOwnership) -> None:
    from framework.services.response_write_fences import seal_job_writer_in_session

    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        job = await session.scalar(
            sa.select(BatchJob)
            .where(
                BatchJob.id == ownership.job_id,
                BatchJob.status == "processing",
                BatchJob.claim_token == ownership.token,
                BatchJob.claim_generation == ownership.generation,
                BatchJob.claim_owner_id == ownership.owner_id,
                BatchJob.lease_expires_at > sa.func.clock_timestamp(),
            )
            .with_for_update()
        )
        if job is None:
            return
        metadata = cast(dict[str, Any], job.job_metadata)
        config = metadata["config"]
        slot = _review_slot(config)
        if slot.get("state") not in {"parked", "ready"}:
            raise CompletionReviewError("Only a parked native review can queue after runner drain")
        state = _state(metadata)
        deadline = min(state.review_deadline or state.execution_deadline, state.execution_deadline)
        await seal_job_writer_in_session(session, ownership, outcome="parked")
        job.status = "queued"
        job.run_after = None if slot["state"] == "ready" else deadline
        job.started_at = None
        job.completed_at = None
        job.error = None
        job.claim_token = None
        job.claim_started_at = None
        job.claim_owner_id = None
        job.lease_expires_at = None
        job.heartbeat_at = None


async def record_review_input_in_session(
    session: AsyncSession, job_id: str, *, caller: ReviewCaller, part: ConversationPartData, now: datetime
) -> CompletionReviewState:
    row = await _locked_job(session, job_id)
    _authorize(row, caller)
    state = _state(row["metadata"])
    db = await get_database()
    existing_row = await session.get(ConversationPart, part.id)
    existing = db._conversation_part_to_data(existing_row) if existing_row is not None else None
    if existing is not None:
        if (
            existing.content != part.content
            or existing.conversation_id != part.conversation_id
            or existing.parent_call_id != part.parent_call_id
            or existing.root_call_id != part.root_call_id
            or existing.part_type != "user"
            or existing.extra_metadata.get("injected") is not True
        ):
            raise CompletionReviewError("Review input identity was reused with different content")
        return state
    _require_live(row, state, now)
    if state.phase in {"accepted", "expired"}:
        raise CompletionReviewError(f"Cannot add input to a {state.phase} completion review")
    if (
        part.part_type != "user"
        or part.conversation_id != row["metadata"]["config"]["conversation_id"]
        or part.parent_call_id != row["metadata"]["config"]["tool_call_id"]
        or part.root_call_id != row["metadata"]["config"]["root_call_id"]
        or part.extra_metadata.get("injected") is not True
        or not part.content
    ):
        raise CompletionReviewError("Review input must be an injected user part in this task")
    from framework.services.response_write_fences import WriterIntentTarget, capture_current_writer_in_session

    issuer = await capture_current_writer_in_session(
        session,
        WriterIntentTarget(kind="scope", conversation_id=part.conversation_id),
    )
    if issuer.actor_id != caller.user_id or issuer.tenant_name != caller.tenant_id:
        raise CompletionReviewError("Review input does not belong to the actual current writer")
    # This is parent-authored task input, not human input owned by the follow-up
    # run's root. The locked task and _authorize checks above establish the exact
    # recipient; use the same narrow insert path as parent-to-child messages.
    await db._insert_conversation_part_in_session(session, part, commit=False)
    phase = "revision_pending" if state.phase in {"awaiting_review", "revision_pending"} else "working"
    state = state.model_copy(
        update={
            "phase": phase,
            "review_deadline": None,
            "input_revision": state.input_revision + 1,
            "latest_input_part_id": part.id,
        }
    )
    metadata = {**row["metadata"], REVIEW_METADATA_KEY: state.model_dump(mode="json")}
    config = metadata["config"]
    slot = config.get(_CONTINUATION_KEY)
    if isinstance(slot, dict) and slot.get("kind") == _CONTINUATION_KIND and slot.get("state") == "parked":
        slot = {**slot, "state": "ready", "resume_part_id": part.id}
        metadata["config"] = {**config, _CONTINUATION_KEY: slot}
        await session.execute(
            sa.text("UPDATE batch_jobs SET run_after=NULL WHERE id=:job_id AND status='queued'"),
            {"job_id": job_id},
        )
    await _store(session, job_id, metadata)
    return state


async def record_child_review_input_in_session(
    session: AsyncSession,
    job_id: str,
    *,
    child_job_id: str,
    part: ConversationPartData,
    now: datetime,
) -> CompletionReviewState:
    """Admit an exact owned child's completion notice into a live manager review."""
    row = await _locked_job(session, job_id)
    metadata, config = row["metadata"], row["metadata"]["config"]
    child = (
        (
            await session.execute(
                sa.text("SELECT metadata, created_by_user_id FROM batch_jobs WHERE id=:child_job_id"),
                {"child_job_id": child_job_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    child_metadata = child["metadata"] if child is not None else None
    child_config = child_metadata.get("config") if isinstance(child_metadata, dict) else None
    if (
        child is None
        or not isinstance(child_config, dict)
        or child_metadata.get("operation") not in {"sub_agent_async", "tool_async"}
        or child_config.get("parent_call_id") != config["tool_call_id"]
        or child_config.get("conversation_id") != config["conversation_id"]
        or child_metadata.get("tenant_id") != metadata.get("tenant_id")
        or child["created_by_user_id"] != row["created_by_user_id"]
        or part.part_type != "user"
        or part.conversation_id != config["conversation_id"]
        or part.parent_call_id != config["tool_call_id"]
        or part.root_call_id != config["root_call_id"]
        or part.extra_metadata.get("injected") is not True
        or not part.content
    ):
        raise CompletionReviewError("Child notice does not belong to this review manager")
    state = _state(metadata)
    db = await get_database()
    existing_row = await session.get(ConversationPart, part.id)
    existing = db._conversation_part_to_data(existing_row) if existing_row is not None else None
    if existing is not None:
        if (
            existing.content != part.content
            or existing.conversation_id != part.conversation_id
            or existing.parent_call_id != part.parent_call_id
            or existing.root_call_id != part.root_call_id
            or existing.part_type != "user"
            or existing.extra_metadata.get("injected") is not True
        ):
            raise CompletionReviewError("Child notice identity was reused with different content")
        return state
    _require_live(row, state, now)
    if state.phase in {"accepted", "expired"}:
        raise CompletionReviewError(f"Cannot add input to a {state.phase} completion review")
    await db.create_conversation_part(part, session=session)
    state = state.model_copy(
        update={
            "phase": "revision_pending" if state.phase in {"awaiting_review", "revision_pending"} else "working",
            "review_deadline": None,
            "input_revision": state.input_revision + 1,
            "latest_input_part_id": part.id,
        }
    )
    updated = {**metadata, REVIEW_METADATA_KEY: state.model_dump(mode="json")}
    slot = config.get(_CONTINUATION_KEY)
    if isinstance(slot, dict) and slot.get("kind") == _CONTINUATION_KIND and slot.get("state") == "parked":
        updated["config"] = {**config, _CONTINUATION_KEY: {**slot, "state": "ready", "resume_part_id": part.id}}
        await session.execute(
            sa.text("UPDATE batch_jobs SET run_after=NULL WHERE id=:job_id AND status='queued'"),
            {"job_id": job_id},
        )
    await _store(session, job_id, updated)
    return state


async def decide_review_in_session(
    session: AsyncSession,
    job_id: str,
    *,
    caller: ReviewCaller,
    decision: ReviewDecision,
    decision_part_id: str,
    correction: ConversationPartData | None,
    now: datetime,
) -> CompletionReviewState:
    if decision.disposition == "accept" and correction is not None:
        raise CompletionReviewError("Acceptance cannot include a correction")
    row = await _locked_job(session, job_id)
    _authorize(row, caller)
    state = _state(row["metadata"])
    if (
        state.phase == "accepted"
        and state.proposal_part_id == decision.proposal_part_id
        and decision.disposition == "accept"
    ):
        return state
    if (
        decision.disposition == "revise"
        and state.phase == "revision_pending"
        and state.latest_input_part_id == decision_part_id
    ):
        return state
    _require_live(row, state, now)
    if state.phase != "awaiting_review" or state.proposal_part_id != decision.proposal_part_id:
        raise CompletionReviewStaleDecision(state)
    if decision.disposition == "revise":
        if correction is None or correction.id != decision_part_id:
            raise CompletionReviewError("Revision requires its exact persisted correction identity")
        return await record_review_input_in_session(session, job_id, caller=caller, part=correction, now=now)
    if await has_unfinished_children_in_session(
        session,
        conversation_id=row["metadata"]["config"]["conversation_id"],
        parent_call_id=row["metadata"]["config"]["tool_call_id"],
    ):
        raise CompletionReviewNotReady("Cannot accept a task with unfinished child obligations")
    state = state.model_copy(update={"phase": "accepted", "decision_part_id": decision_part_id})
    metadata = {**row["metadata"], REVIEW_METADATA_KEY: state.model_dump(mode="json")}
    config = metadata["config"]
    slot = _review_slot(config)
    if slot.get("state") == "parked":
        metadata["config"] = {**config, _CONTINUATION_KEY: {**slot, "state": "ready", "resume_part_id": None}}
        await session.execute(
            sa.text("UPDATE batch_jobs SET run_after=NULL WHERE id=:job_id AND status='queued'"),
            {"job_id": job_id},
        )
    await _store(session, job_id, metadata)
    return state


async def publish_proposal(
    ownership: BatchJobOwnership,
    *,
    part: ConversationPartData,
    consumed_revision: int,
    now: datetime,
) -> CompletionReviewState:
    from framework.execution.runtime_scope_snapshot import require_runtime_scope_snapshot
    from framework.services.outbox_handlers import HANDLER_TRIGGER_CHILD_MESSAGE_WAKE
    from framework.services.outbox_service import enqueue_outbox_in_session, schedule_outbox_apply
    from framework.services.sub_agent_messaging_service import _reserve_parent_message_wake

    db = await get_database()
    async with db.async_session_factory() as session:
        await lock_processing_claim_in_session(session, ownership)
        row = await _locked_job(session, ownership.job_id)
        metadata, config = row["metadata"], row["metadata"]["config"]
        state = _state(metadata)
        _require_live(row, state, now)
        try:
            runtime_scope_snapshot = require_runtime_scope_snapshot(metadata, owner="completion-review child wake")
        except (TypeError, ValueError) as exc:
            raise CompletionReviewError(str(exc)) from exc
        if (
            part.part_type != "agent_text"
            or part.conversation_id != config["conversation_id"]
            or part.parent_call_id != config["tool_call_id"]
            or part.call_id != config["tool_call_id"]
            or part.root_call_id != config["root_call_id"]
            or not part.content
            or part.status != "completed"
            or part.error_info is not None
            or part.replaced_at is not None
        ):
            raise CompletionReviewError("Proposal does not identify this task's completed assistant output")
        if (
            state.phase == "awaiting_review"
            and state.proposal_part_id == part.id
            and state.proposal_revision == consumed_revision
        ):
            existing_row = await session.scalar(
                sa.select(ConversationPart).where(ConversationPart.id == part.id).with_for_update()
            )
            existing = db._conversation_part_to_data(existing_row) if existing_row is not None else None
            if (
                existing is None
                or existing.conversation_id != part.conversation_id
                or existing.parent_call_id != part.parent_call_id
                or existing.root_call_id != part.root_call_id
                or existing.call_id != part.call_id
                or existing.part_type != part.part_type
                or existing.content != part.content
                or existing.status != "completed"
                or existing.error_info is not None
                or existing.replaced_at is not None
                or existing.extra_metadata.get("completion_proposal") is not True
            ):
                raise CompletionReviewError("Published proposal no longer matches its durable assistant output")
            return state
        if state.phase not in {"working", "revision_pending"} or consumed_revision != state.input_revision:
            raise CompletionReviewNotReady("Proposal has not consumed newer owned input")
        if await has_unfinished_children_in_session(
            session, conversation_id=config["conversation_id"], parent_call_id=config["tool_call_id"]
        ):
            raise CompletionReviewNotReady("Proposal has unfinished child obligations")
        earlier_proposal = await session.scalar(
            sa.select(ConversationPart.id).where(
                ConversationPart.id == part.id,
                ConversationPart.extra_metadata["completion_proposal"].astext == "true",
            )
        )
        if earlier_proposal is not None:
            raise CompletionReviewError("An earlier completion proposal cannot be republished for a new revision")
        rejection = await _reserve_parent_message_wake(
            tenant_id=metadata["tenant_id"],
            conversation_id=config["conversation_id"],
            child_call_id=config["tool_call_id"],
            job_id=ownership.job_id,
            session=session,
        )
        if rejection is not None:
            raise CompletionReviewError(rejection)
        if metadata.get("budget_context") is None:
            raise CompletionReviewError("Parent review requires the job's saved budget projection")
        existing_row = await session.scalar(
            sa.select(ConversationPart).where(ConversationPart.id == part.id).with_for_update()
        )
        existing = db._conversation_part_to_data(existing_row) if existing_row is not None else None
        proposal_metadata = {
            **part.extra_metadata,
            "completion_proposal": True,
            "final_response": False,
            "message_kind": "child_agent_message",
            "stream_state": "completed",
            "partial": False,
        }
        if existing is None:
            await db.create_conversation_part(
                part.model_copy(update={"status": "completed", "extra_metadata": proposal_metadata}),
                session=session,
            )
        else:
            if (
                existing.conversation_id != part.conversation_id
                or existing.parent_call_id != part.parent_call_id
                or existing.root_call_id != part.root_call_id
                or existing.call_id != part.call_id
                or existing.part_type != part.part_type
                or existing.content != part.content
                or existing.replaced_at is not None
            ):
                raise CompletionReviewError("Proposal cannot promote a different assistant output")
            if existing.extra_metadata.get("completion_proposal") is True:
                raise CompletionReviewError("An earlier completion proposal cannot be republished for a new revision")
            await db.update_conversation_part(
                part.id,
                {"status": "completed", "extra_metadata": {**existing.extra_metadata, **proposal_metadata}},
                session=session,
            )
        outbox_payload = {
            "user_id": row["created_by_user_id"],
            "job_id": ownership.job_id,
            "conversation_id": part.conversation_id,
            "sub_agent_name": config["tool_name"],
            "child_call_id": config["tool_call_id"],
            "message": part.content,
            "wants_reply": False,
            "seq": part.seq,
            "message_part_id": part.id,
            "completion_review": {"proposal_part_id": part.id},
            "model_policy_overlay": metadata["model_policy_overlay"],
            "budget_context": metadata["budget_context"],
            "runtime_scope_snapshot": (
                runtime_scope_snapshot.to_payload() if runtime_scope_snapshot is not None else None
            ),
        }
        outbox_id = await enqueue_outbox_in_session(session, HANDLER_TRIGGER_CHILD_MESSAGE_WAKE, outbox_payload)
        review_deadline = min(now + timedelta(seconds=REVIEW_TIMEOUT_SECONDS), state.execution_deadline)
        state = state.model_copy(
            update={
                "phase": "awaiting_review",
                "review_deadline": review_deadline,
                "proposal_revision": state.input_revision,
                "proposal_part_id": part.id,
                "proposal_outbox_id": outbox_id,
            }
        )
        slot = _review_slot(config)
        config = {
            **config,
            _CONTINUATION_KEY: {
                **slot,
                "state": "parked",
                "deadline": review_deadline.isoformat(),
                "resume_part_id": None,
            },
        }
        metadata = {**metadata, "config": config, REVIEW_METADATA_KEY: state.model_dump(mode="json")}
        await _store(session, ownership.job_id, metadata)
        await session.commit()
    schedule_outbox_apply(outbox_id, HANDLER_TRIGGER_CHILD_MESSAGE_WAKE, outbox_payload)
    return state


__all__ = [
    "CompletionReviewError",
    "CompletionReviewNotReady",
    "CompletionReviewStaleDecision",
    "CompletionReviewTimeoutError",
    "decide_review_in_session",
    "initialize_review",
    "initialize_review_in_session",
    "prepare_review_resume",
    "publish_proposal",
    "queue_drained_review_continuation",
    "record_review_input_in_session",
    "record_child_review_input_in_session",
    "save_turn_budget_checkpoint",
    "start_review_attempt",
]
