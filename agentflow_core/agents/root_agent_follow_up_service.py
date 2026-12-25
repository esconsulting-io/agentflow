"""Shared root-agent follow-up execution helpers."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import aclosing, asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from typing import Any

from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.response_write_fences import bind_response_root
from agentflow_core.agents.root_history import rebuild_root_history, root_history_checkpoint
from agentflow_core.batch.child_notice_receipts import child_notice_metadata
from agentflow_core.chat_runs.agent_chat_runtime import (
    record_conversation_run_event_markers,
    root_end_cancelled_info,
    root_event_run_status,
    settle_conversation_run,
)
from agentflow_core.context.tool_context import get_tenant_context
from agentflow_core.conversation_management.conversation_service import (
    ConversationService,
    is_duplicate_conversation_part_error,
)
from agentflow_core.database.base import CONVERSATION_RUN_OPEN_STATUSES, CONVERSATION_RUN_TERMINAL_STATUSES
from agentflow_core.database.child_notice_receipts import CHILD_NOTICE_RECEIPT_KEY
from agentflow_core.database.connection import resolved_tenant_name
from agentflow_core.database.job_control.root_turn_authority import (
    RootTurnLease,
    check_current_root_turn,
    current_root_turn,
)
from agentflow_core.database.migration_models import EXECUTION_KIND_KEY
from agentflow_core.execution.background_errors import BackgroundTurnDeferred
from agentflow_core.execution.background_turn_priority import background_turn_priority
from agentflow_core.execution.root_turn import RootTurnBusy, hold_root_turn
from agentflow_core.execution.root_turn_authority import bind_root_turn
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution.runtime_partition import bound_scope_partition
from agentflow_core.model_requests.message_seq import without_input_seq
from agentflow_core.models.executable import reserve_owned_seq_block
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import error_payload_from_exception
from agentflow_core.streaming.artifact_parsers import prime_tenant_artifact_types_best_effort
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.kwargs_utils import build_call_id
from agentflow_core.utils.validation import is_exact_str, require_trimmed_str

logger = get_logger()


@dataclass(frozen=True)
class AgentFollowUpResult:
    """Result of a hidden-seed follow-up attempt.

    ``error`` carries the run's terminal failure info when the follow-up agent
    run emitted a root error/cancellation event; it is ``None`` for a clean
    completion or a skip. ``agent.run`` reports failures as in-stream
    ``Event.error`` root events rather than raising, so callers must inspect
    this field instead of treating "returned without exception" as success.
    """

    seed_part_id: str
    skipped: bool
    error: dict[str, Any] | None = None
    root_call_id: str | None = None

    @property
    def failed(self) -> bool:
        return self.error is not None


async def remove_seed_part_from_history(
    *,
    conversation_id: str,
    seed_part_id: str,
    history: list[JsonObject],
) -> list[JsonObject]:
    """Remove an already-persisted seed part from preloaded history by seq.

    Matches against the per-message ``_seq`` stamped by the history rebuilder.
    """
    seed_part = await ConversationService.get_conversation_part(seed_part_id, conversation_id=conversation_id)
    seed_seq = seed_part.seq if seed_part is not None else None

    if seed_seq is None:
        return history

    return without_input_seq(history, seed_seq)


async def _completed_seed_root_call_id(conversation_id: str, seed_part: Any) -> str | None:
    return await ConversationService.get_completed_follow_up_root_call_id(
        conversation_id, seed_part.id, seed_part.root_call_id
    )


async def trigger_agent_follow_up(
    *,
    conversation_id: str,
    prompt: str,
    seed_part_id: str,
    trigger_type: str,
    trigger_display: str,
    call_id_prefix: str,
    root_call_id: str | None = None,
    extra_metadata: JsonObject | None = None,
    run_on_duplicate_seed: bool = False,
    run_on_incomplete_duplicate_seed: bool = False,
    run_kwargs: Mapping[str, object] | None = None,
    prepare_run_kwargs: Callable[[], Awaitable[Mapping[str, object]]] | None = None,
    conversation_run_id: str | None = None,
    run_user_id: str | None = None,
    expected_agent_id: str | None = None,
    background: bool = False,
    capacity: asyncio.Semaphore | None = None,
    prepare_prompt: Callable[[], Awaitable[str | None]] | None = None,
    receipt: bool = False,
    after_turn: Callable[[AgentFollowUpResult], Awaitable[None]] | None = None,
) -> AgentFollowUpResult:
    """Persist a hidden user seed and run the conversation's root agent.

    Preparation rebuilds canonical history after seed admission and excludes the
    seed's exact sequence because Agent.run appends it as the current input.

    ``run_on_incomplete_duplicate_seed`` allows durable retries to reuse an
    existing hidden seed only until a completed root response exists under it.

    The turn runs under the conversation's root-turn lease. ``conversation_run_id``
    is bound to that lease and settled before it is released: completed on a
    clean run or skip, failed when the run reported or raised an error.

    A ``background`` turn never waits: an admitted foreground run, a busy lease
    or a full ``capacity`` raises ``BackgroundTurnDeferred``, and so does a
    foreground run admitted before one of its later model calls. Capacity is
    taken only once the lease is held. ``prepare_prompt`` runs under the lease
    and returns the prompt, or ``None`` to skip. A ``receipt`` seed is a
    child-notice receipt: a duplicate seed reruns only while it is unconsumed,
    and a rerun delivers exactly the saved seed. ``after_turn`` runs after a
    successful, non-skipped turn, still under the lease and before settlement.
    A yielded turn finishes the conversation saves it already committed, then
    settles its run as cancelled without an error.
    """
    if capacity is not None and not background:
        raise ValueError("Follow-up capacity applies only to background turns")
    settlement = _RunSettlement(conversation_run_id)
    run_call_id = root_call_id or build_call_id(call_id_prefix)
    try:
        conversation = await ConversationService.get_conversation(conversation_id)
        if not conversation or not conversation.agent_id:
            raise ValueError(f"Conversation '{conversation_id}' is missing an agent_id required for follow-up.")
        if background and await ConversationService.has_active_foreground_run(conversation_id):
            raise BackgroundTurnDeferred("Background turn deferred for an admitted foreground run")

        # Background follow-ups run as an internal principal with no request scope. Bind the
        # conversation's durable partition so conversation, Wiki, and Memory access stay in it.
        with bound_scope_partition(conversation.scope_partition_key, creation_scope=conversation.creation_scope):
            tenant_id, context_user_id = get_tenant_context()
            execution_tenant = tenant_id if tenant_id is not None else resolved_tenant_name()
            if execution_tenant is None:
                raise ValueError("A persisted follow-up requires its canonical tenant")
            effective_user_id = _optional_exact_user_id(run_user_id) or context_user_id
            if background:
                conversation_run_id, run_call_id = await _adopt_background_run(
                    conversation_id=conversation_id,
                    seed_part_id=seed_part_id,
                    conversation_run_id=conversation_run_id,
                    root_call_id=root_call_id,
                    run_call_id=run_call_id,
                    settlement=settlement,
                )
            if conversation_run_id is None:
                conversation_run_id = await _create_follow_up_run(
                    conversation_id=conversation_id,
                    agent_id=conversation.agent_id,
                    seed_part_id=seed_part_id,
                    run_call_id=run_call_id,
                    user_id=effective_user_id,
                    background=background,
                    settlement=settlement,
                )

            # Serialize the whole seed-and-run critical section per conversation so two
            # near-simultaneous follow-ups (or a follow-up racing a foreground turn) do
            # not reserve seq blocks and rebuild/append root history concurrently.
            try:
                async with hold_root_turn(
                    # A bound tool-context tenant must be the database tenant; hold_root_turn checks it.
                    tenant_id=execution_tenant,
                    conversation_id=conversation_id,
                    run_id=conversation_run_id,
                    acquisition_timeout_seconds=0 if background else None,
                ) as turn_lease:
                    with bind_root_turn(turn_lease), bind_response_root(run_call_id):
                        try:
                            async with _admitted_capacity(capacity):
                                with (
                                    background_turn_priority(root_call_id=run_call_id, conversation_id=conversation_id)
                                    if background
                                    else nullcontext()
                                ):
                                    result = await _run_follow_up_turn(
                                        conversation_id=conversation_id,
                                        prompt=prompt,
                                        seed_part_id=seed_part_id,
                                        trigger_type=trigger_type,
                                        trigger_display=trigger_display,
                                        run_call_id=run_call_id,
                                        extra_metadata=extra_metadata,
                                        run_on_duplicate_seed=run_on_duplicate_seed,
                                        run_on_incomplete_duplicate_seed=run_on_incomplete_duplicate_seed,
                                        run_kwargs=run_kwargs,
                                        prepare_run_kwargs=prepare_run_kwargs,
                                        expected_agent_id=expected_agent_id,
                                        conversation_run_id=conversation_run_id,
                                        tenant_id=tenant_id,
                                        effective_user_id=effective_user_id,
                                        prepare_prompt=prepare_prompt,
                                        receipt=receipt,
                                        lease=turn_lease,
                                    )
                            if after_turn is not None and result.error is None and not result.skipped:
                                await after_turn(result)
                        except BaseException as exc:
                            # Settle before the lease is released: a released owner has settled its run.
                            await settlement.settle_after(exc)
                            raise
                        return await _settle_follow_up_result(settlement, result)
            except RootTurnBusy as exc:
                if not background:
                    raise
                raise BackgroundTurnDeferred(
                    "Background turn deferred while another turn owns the conversation"
                ) from exc
    except BaseException as exc:
        await settlement.settle_after(exc)
        raise


@asynccontextmanager
async def _admitted_capacity(capacity: asyncio.Semaphore | None) -> AsyncIterator[None]:
    """Take a background slot without waiting; only admitted turns hold one."""
    if capacity is None:
        yield
        return
    if capacity.locked():
        raise BackgroundTurnDeferred("Background turn deferred for capacity")
    await capacity.acquire()
    try:
        yield
    finally:
        capacity.release()


@dataclass
class _RunSettlement:
    """Settle a follow-up's bound run exactly once, without replacing the turn's own exception."""

    run_id: str | None
    settled: bool = False

    async def settle(self, *, status: str, error_info: dict[str, Any] | None) -> dict[str, Any] | None:
        if self.settled:
            return None
        self.settled = True
        return await settle_conversation_run(run_id=self.run_id, status=status, error_info=error_info)

    async def settle_after(self, exc: BaseException) -> None:
        if isinstance(exc, BackgroundTurnDeferred):
            # A yield is not a failure; its durable job runs the turn again. A cancelled run rejects every
            # save still being applied, so the ones this turn committed finish first, under its lease.
            lease = current_root_turn()
            try:
                if lease is not None:
                    await lease.finish_saves()
            finally:
                await self.settle(status="cancelled", error_info=None)
        elif isinstance(exc, Exception):
            await self.settle(status="failed", error_info=error_payload_from_exception(exc))
        else:
            await self.settle(status="cancelled", error_info=None)


async def _adopt_background_run(
    *,
    conversation_id: str,
    seed_part_id: str,
    conversation_run_id: str | None,
    root_call_id: str | None,
    run_call_id: str,
    settlement: _RunSettlement,
) -> tuple[str | None, str]:
    """Bind a background turn to its existing open run, or reset for a fresh attempt after a terminal one."""
    existing_run = None
    if conversation_run_id is not None:
        existing_run = await ConversationService.get_run(conversation_run_id)
    elif root_call_id is not None:
        existing_run = await ConversationService.get_run_by_root_call_id(run_call_id)
    if conversation_run_id is not None and existing_run is None:
        raise ValueError("Background follow-up conversation run no longer exists")
    if existing_run is None:
        return conversation_run_id, run_call_id
    if existing_run.conversation_id != conversation_id:
        raise ValueError("Background follow-up run belongs to another conversation")
    if root_call_id is not None and existing_run.root_call_id != root_call_id:
        raise ValueError("Background follow-up run does not match its root call")
    if existing_run.status in CONVERSATION_RUN_TERMINAL_STATUSES:
        # A yielded attempt is immutable. A later attempt uses the same logical
        # input, while an unfinished peer attempt retains its open-message slot.
        active_attempts = await ConversationService.list_runs(
            conversation_id, message_id=seed_part_id, statuses=CONVERSATION_RUN_OPEN_STATUSES, limit=1
        )
        if active_attempts:
            raise BackgroundTurnDeferred("An earlier attempt still owns this follow-up input")
        attempt_call_id = build_call_id(f"{run_call_id}_attempt")
        settlement.run_id = None
        return None, attempt_call_id
    existing_call_id = require_trimmed_str(existing_run.root_call_id, "root_call_id")
    settlement.run_id = existing_run.id
    return existing_run.id, existing_call_id


async def _create_follow_up_run(
    *,
    conversation_id: str,
    agent_id: str,
    seed_part_id: str,
    run_call_id: str,
    user_id: str | None,
    background: bool,
    settlement: _RunSettlement,
) -> str:
    """Create the conversation run a follow-up records under and bind it to the settlement."""
    if user_id is None:
        raise ValueError("A persisted follow-up requires its actual execution actor")
    actual_run = await ConversationService.create_run(
        conversation_id=conversation_id,
        message_id=seed_part_id if background else None,
        root_call_id=run_call_id,
        user_id=user_id,
        metadata={
            "source": "follow_up",
            "agent_id": agent_id,
            EXECUTION_KIND_KEY: "background" if background else "foreground",
        },
    )
    settlement.run_id = actual_run.id
    return actual_run.id


async def _settle_follow_up_result(settlement: _RunSettlement, result: AgentFollowUpResult) -> AgentFollowUpResult:
    """Settle the bound run from a finished turn; a settlement failure replaces the result's error."""
    cancelled = result.error is not None and result.error.get("error_type") == "OperationCancelled"
    failure = await settlement.settle(
        status="cancelled" if cancelled else "failed" if result.failed else "completed",
        error_info=None if cancelled else result.error,
    )
    return result if failure is None else replace(result, error=failure)


async def _run_follow_up_turn(
    *,
    conversation_id: str,
    prompt: str,
    seed_part_id: str,
    trigger_type: str,
    trigger_display: str,
    run_call_id: str,
    extra_metadata: dict[str, Any] | None,
    run_on_duplicate_seed: bool,
    run_on_incomplete_duplicate_seed: bool,
    run_kwargs: Mapping[str, object] | None,
    prepare_run_kwargs: Callable[[], Awaitable[Mapping[str, object]]] | None,
    expected_agent_id: str | None,
    conversation_run_id: str | None,
    tenant_id: str | None,
    effective_user_id: str | None,
    prepare_prompt: Callable[[], Awaitable[str | None]] | None,
    receipt: bool,
    lease: RootTurnLease,
) -> AgentFollowUpResult:
    existing_seed, run_existing_seed, completed_root_call_id = await _existing_seed_state(
        conversation_id=conversation_id,
        seed_part_id=seed_part_id,
        run_on_duplicate_seed=run_on_duplicate_seed,
        run_on_incomplete_duplicate_seed=run_on_incomplete_duplicate_seed,
        receipt=receipt,
        lease=lease,
    )
    if existing_seed is not None and not run_existing_seed:
        _log_seed_exists(conversation_id, seed_part_id, trigger_type, continuing=False)
        return AgentFollowUpResult(seed_part_id=seed_part_id, skipped=True, root_call_id=completed_root_call_id)

    # Re-read under the lease: the root agent may have changed while this turn waited for ownership.
    conversation = await ConversationService.get_conversation(conversation_id)
    if not conversation or not conversation.agent_id:
        raise ValueError(f"Conversation '{conversation_id}' is missing an agent_id required for follow-up.")
    if expected_agent_id is not None and conversation.agent_id != expected_agent_id:
        raise ValueError("Background follow-up root agent changed")
    if prepare_prompt is not None:
        prepared = await prepare_prompt()
        if prepared is None:
            return AgentFollowUpResult(seed_part_id=seed_part_id, skipped=True)
        prompt = prepared
    run_options: dict[str, Any] = dict(run_kwargs or {})
    if prepare_run_kwargs is not None:
        run_options.update(await prepare_run_kwargs())

    if tenant_id:
        await prime_tenant_artifact_types_best_effort(tenant_id)
    agent = await AgentFactory.create_from_db(conversation.agent_id)
    if not agent.config.available:
        raise ValueError(f"Agent '{agent.name}' is not available in this workspace.")

    # The seed row takes the block's first seq and the run owns the rest,
    # so the follow-up run and the tool or sub-agent work it starts never
    # write a seq the database hands to a concurrent writer.
    seed_seq, seq_block_end = await reserve_owned_seq_block(conversation_id)
    seed = await _persist_follow_up_seed(
        conversation_id=conversation_id,
        prompt=prompt,
        seed_part_id=seed_part_id,
        trigger_type=trigger_type,
        trigger_display=trigger_display,
        run_call_id=run_call_id,
        extra_metadata=extra_metadata,
        run_on_duplicate_seed=run_on_duplicate_seed,
        receipt=receipt,
        lease=lease,
        seed_seq=seed_seq,
        existing_seed=existing_seed,
    )
    if seed is None:
        return AgentFollowUpResult(seed_part_id=seed_part_id, skipped=True)

    history = await _preload_root_history(conversation_id, conversation, seed.input_seq, run_options)
    _bind_run_options(
        run_options,
        seed=seed,
        lease=lease,
        conversation_run_id=conversation_run_id,
        effective_user_id=effective_user_id,
    )
    event_stream = agent.run(
        input=seed.prompt,
        stream=False,
        verbose=False,
        call_id=run_call_id,
        conversation_id=conversation_id,
        message_id=seed_part_id,
        conversation_history=history,
        initial_seq=seed_seq + 1,
        seq_block_end=seq_block_end,
        **run_options,
    )
    # Cancellation can interrupt the consumer while the agent is suspended at a yield. Close its stream
    # before settling the run and releasing the writer lease so partial text and owned work can finalize.
    async with aclosing(event_stream):
        run_error = await _drain_follow_up_events(
            event_stream,
            conversation_id=conversation_id,
            run_call_id=run_call_id,
            effective_user_id=effective_user_id,
            conversation_run_id=conversation_run_id,
        )
    return AgentFollowUpResult(seed_part_id=seed_part_id, skipped=False, error=run_error, root_call_id=run_call_id)


@dataclass
class _SeedInput:
    """The persisted row a follow-up run takes as its current input."""

    prompt: str
    input_seq: int
    started_at: Any
    receipt_seq: int | None = None
    receipt_input: Any = None


def _log_seed_exists(conversation_id: str, seed_part_id: str, trigger_type: str, *, continuing: bool) -> None:
    logger.info(
        "Follow-up seed part already exists",
        data={
            "conversation_id": conversation_id,
            "seed_part_id": seed_part_id,
            "trigger_type": trigger_type,
            "continuing": continuing,
        },
    )


async def _existing_seed_state(
    *,
    conversation_id: str,
    seed_part_id: str,
    run_on_duplicate_seed: bool,
    run_on_incomplete_duplicate_seed: bool,
    receipt: bool,
    lease: RootTurnLease,
) -> tuple[Any, bool, str | None]:
    """Return the already-persisted seed (if any), whether to rerun it, and its completed root call."""
    run_existing_seed = False
    completed_root_call_id = None
    existing_seed = None
    if not run_on_duplicate_seed:
        existing_seed = await ConversationService.get_conversation_part(seed_part_id, conversation_id=conversation_id)
    if existing_seed is not None:
        if receipt and existing_seed.extra_metadata.get(CHILD_NOTICE_RECEIPT_KEY) is True:
            # A successful root run consumed this receipt; its delivery is complete.
            run_existing_seed = run_on_incomplete_duplicate_seed and existing_seed.seq in lease.unconsumed_receipt_seqs
        else:
            # Seeds persisted before receipts finish once a completed root response exists.
            if run_on_incomplete_duplicate_seed:
                completed_root_call_id = await _completed_seed_root_call_id(conversation_id, existing_seed)
                run_existing_seed = completed_root_call_id is None
    return existing_seed, run_existing_seed, completed_root_call_id


def _follow_up_seed_metadata(
    *, trigger_type: str, trigger_display: str, extra_metadata: dict[str, Any] | None, receipt: bool
) -> dict[str, Any]:
    metadata = {
        "ui_hidden": True,
        "trigger_type": trigger_type,
        "trigger_display": trigger_display,
    }
    if extra_metadata:
        metadata.update(extra_metadata)
    if receipt:
        metadata = child_notice_metadata(
            trigger_type=trigger_type,
            trigger_display=trigger_display,
            source={} if extra_metadata is None else extra_metadata,
        )
    return metadata


async def _persist_follow_up_seed(
    *,
    conversation_id: str,
    prompt: str,
    seed_part_id: str,
    trigger_type: str,
    trigger_display: str,
    run_call_id: str,
    extra_metadata: dict[str, Any] | None,
    run_on_duplicate_seed: bool,
    receipt: bool,
    lease: RootTurnLease,
    seed_seq: int,
    existing_seed: Any,
) -> _SeedInput | None:
    """Write the hidden seed (unless rerunning ``existing_seed``); ``None`` means skip the duplicate.

    The live run must stamp its ``<sent_at/>`` anchor from the very row a
    later rebuild will stamp from, or turn N's prompt-cache prefix cannot
    be read back on turn N+1. Both branches below have that row.
    """
    seed = _SeedInput(prompt=prompt, input_seq=seed_seq, started_at=None)
    if existing_seed is None:
        metadata = _follow_up_seed_metadata(
            trigger_type=trigger_type, trigger_display=trigger_display, extra_metadata=extra_metadata, receipt=receipt
        )
        try:
            seed_part = await ConversationService.add_user_message_part(
                conversation_id=conversation_id,
                content=prompt,
                seq=seed_seq,
                part_id=seed_part_id,
                root_call_id=run_call_id,
                extra_metadata=metadata,
            )
            seed.started_at = seed_part.started_at
            if receipt:
                seed.receipt_seq = seed_part.seq
                seed.receipt_input = seed_part
                lease.unconsumed_receipt_seqs.add(seed.receipt_seq)
        except Exception as exc:
            if not is_duplicate_conversation_part_error(exc):
                raise
            _log_seed_exists(conversation_id, seed_part_id, trigger_type, continuing=run_on_duplicate_seed)
            if not run_on_duplicate_seed:
                return None
            existing_seed = await ConversationService.get_conversation_part(
                seed_part_id, conversation_id=conversation_id
            )
            if existing_seed is None:
                raise
    if existing_seed is not None:
        seed.started_at = existing_seed.started_at
        seed.input_seq = existing_seed.seq
        if receipt:
            seed.prompt = require_trimmed_str(existing_seed.content, "follow-up seed content")
            if existing_seed.extra_metadata.get(CHILD_NOTICE_RECEIPT_KEY) is True:
                seed.receipt_seq = seed.input_seq
                seed.receipt_input = existing_seed
    return seed


async def _preload_root_history(
    conversation_id: str, conversation: Any, input_seq: int, run_options: dict[str, Any]
) -> list[dict[str, Any]]:
    """Rebuild canonical root history without the run's own input and mark windowed request contexts."""
    checkpoint = root_history_checkpoint(conversation)
    history = await rebuild_root_history(conversation_id, conversation=conversation, checkpoint=checkpoint)
    history = without_input_seq(history, input_seq)
    if checkpoint is not None or run_options.get("request_context") is not None:
        original = run_options.get("request_context")
        request_context = RuntimeContext(memory_enabled=False) if original is None else original.copy()
        request_context.history_windowed = checkpoint is not None
        run_options["request_context"] = request_context
    return history


def _bind_run_options(
    run_options: dict[str, Any],
    *,
    seed: _SeedInput,
    lease: RootTurnLease,
    conversation_run_id: str | None,
    effective_user_id: str | None,
) -> None:
    if seed.receipt_input is not None:
        run_options["child_notice_input"] = seed.receipt_input
    if seed.receipt_seq is not None:
        # The receipt is this run's input; a successful run consumes it.
        lease.input_receipt_seqs.add(seed.receipt_seq)

    if "user_id" in run_options:
        raise ValueError("run_kwargs cannot include user_id; pass run_user_id instead.")
    run_options["history_preloaded"] = True
    # Guardrail audits belong to the run this follow-up records its events under.
    run_options["guardrail_run_id"] = conversation_run_id
    if seed.started_at is not None:
        run_options["user_turn_started_at"] = seed.started_at
    if effective_user_id is not None:
        run_options["user_id"] = effective_user_id


async def _drain_follow_up_events(
    event_stream: AsyncIterator[Any],
    *,
    conversation_id: str,
    run_call_id: str,
    effective_user_id: str | None,
    conversation_run_id: str | None,
) -> dict[str, Any] | None:
    """Drain the run and return its terminal root failure, if any.

    ``agent.run`` reports failures as an in-stream root ``Event.error``
    (or an END event carrying an error result) rather than raising, so the
    drain inspects every event for the run's terminal failure instead of
    discarding them. Reuses the runtime's canonical root-failure detectors
    so "did this follow-up run fail" has one source of truth.
    """
    run_error: dict[str, Any] | None = None
    async for event in event_stream:
        check_current_root_turn()
        await record_conversation_run_event_markers(
            event=event,
            conversation_id=conversation_id,
            user_id=effective_user_id,
            run_id=conversation_run_id,
        )
        if terminal := root_event_run_status(event, run_call_id):
            status, run_error = terminal
            if status == "cancelled":
                run_error = {
                    "error_type": "OperationCancelled",
                    "error_message": "Follow-up turn was cancelled.",
                    **(root_end_cancelled_info(event, run_call_id) or {}),
                }
    return run_error


def _optional_exact_user_id(value: str | None) -> str | None:
    if value is None:
        return None
    if not is_exact_str(value):
        raise ValueError("user_id must be a non-empty exact string")
    return value


__all__ = ["AgentFollowUpResult", "remove_seed_part_from_history", "trigger_agent_follow_up"]
