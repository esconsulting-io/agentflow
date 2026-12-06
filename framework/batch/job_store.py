# pyright: reportCallIssue=false, reportArgumentType=false, reportOptionalMemberAccess=false
"""
Batch job store for LLM operations.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
import contextvars
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import StrEnum
import json
import os
import socket
import time
from typing import TYPE_CHECKING, Any, Literal, TypeVar
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql.asyncpg import dialect as asyncpg_dialect
from sqlalchemy.exc import IntegrityError

from framework.batch.background_follow_up import (
    BACKGROUND_FOLLOW_UP_OPERATION,
    background_result_extra_metadata,
    background_result_output_data,
    build_background_completion_follow_up_payload,
    enqueue_cancelled_child_notice_in_session,
    knowledge_base_scope_from_async_job_config,
)
from framework.batch.subtree_cancellation import (
    SUBTREE_CANCELLATION_OPERATION,
    enqueue_subtree_cancellation_job_in_session,
    schedule_subtree_cancellation,
)
from framework.database.connection import get_current_tenant, get_database
from framework.execution.model_policy_snapshot import RuntimeModelPolicyOverlay
from framework.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_increment
from framework.services.execution_contract import (
    TERMINAL_OUTCOME_USER_STOPPED,
    build_execution_part_id,
    is_execution_request_part_type,
)
from framework.services.execution_service import ExecutionService
from framework.services.outbox_handlers import HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP
from framework.services.outbox_service import enqueue_outbox_in_session, schedule_outbox_apply
from framework.streaming.conversation_stream_notifications import notify_conversation_stream_changed
from framework.utils.async_tasks import cancel_and_drain
from framework.utils.validation import require_non_empty_str

if TYPE_CHECKING:
    from framework.database.base import ConversationPartData

logger = get_logger()
ASYNC_JOB_OPERATIONS = {
    BACKGROUND_FOLLOW_UP_OPERATION,
    "child_message_wake",
    "agent_message_wake",
    SUBTREE_CANCELLATION_OPERATION,
    "sub_agent_async",
    "tool_async",
    "goal_check_now",
    "goal_continuation_follow_up",
    "goal_progress_follow_up",
    "goal_start_follow_up",
    "goal_timer",
    "agent_lab_recommendation",
    "slide_deck_prepare",
    "evaluation_run",
}
ASYNC_JOB_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "submission_unknown"})
ASYNC_JOB_RUNNING_STATUSES = frozenset({"queued", "processing"})

SELF_MANAGED_JOB_MARKER = "request_task"
FAIL_ON_STALE_RECOVERY_POLICY = "fail"
JOB_ITEM_WRITE_CHUNK_SIZE = 1000
STALE_RECOVERY_BATCH_SIZE = 100
PROVIDER_POLL_LEASE_SECONDS = 60
PROVIDER_POLL_HEARTBEAT_INTERVAL_SECONDS = 20.0
_BACKGROUND_COMPLETION_ROLES_BY_OPERATION = {
    "sub_agent_async": "sub-agent",
    "tool_async": "tool",
}
# Internal root wakes heartbeat every 30s; a short lease recovers a dead worker's wake quickly.
_INTERNAL_WAKE_OPERATIONS = frozenset(
    {
        BACKGROUND_FOLLOW_UP_OPERATION,
        "child_message_wake",
        "agent_message_wake",
        SUBTREE_CANCELLATION_OPERATION,
        "goal_progress_follow_up",
        "goal_check_now",
        "goal_continuation_follow_up",
        "goal_start_follow_up",
        "artifact_action_follow_up",
        "goal_progress_after_artifact_action",
        "question_answer_follow_up",
        "integration_connected_follow_up",
        "agent_lab_lane",
        "foreground_approval",
        "foreground_continuation",
        "goal_wait_setup",
    }
)


def is_internal_wake_operation(operation: object) -> bool:
    return isinstance(operation, str) and operation in _INTERNAL_WAKE_OPERATIONS


def _sql_string_set(values: Iterable[str]) -> str:
    return "(" + ", ".join(f"'{value}'" for value in sorted(values)) + ")"


_ASYNC_JOB_OPERATIONS_SQL = _sql_string_set(ASYNC_JOB_OPERATIONS)
# Public task access and routing are narrower than crash recovery: every shared
# short-lease wake must consume the same finite recovery budget.
_ASYNC_RECOVERY_OPERATIONS = frozenset(ASYNC_JOB_OPERATIONS) | _INTERNAL_WAKE_OPERATIONS
_ASYNC_RECOVERY_OPERATIONS_SQL = _sql_string_set(_ASYNC_RECOVERY_OPERATIONS)


class _UnsetModelPolicyOverlay:
    __slots__ = ()


_UNSET_MODEL_POLICY_OVERLAY = _UnsetModelPolicyOverlay()


class _UnsetRuntimeScopeSnapshot:
    __slots__ = ()


_UNSET_RUNTIME_SCOPE_SNAPSHOT = _UnsetRuntimeScopeSnapshot()


def _chunked(items: list[Any], size: int) -> Iterable[list[Any]]:
    for index in range(0, len(items), size):
        yield items[index : index + size]


@dataclass(frozen=True)
class JobMetadata:
    """Lightweight wrapper for metadata stored with each job."""

    operation: str | None = None
    config: dict[str, Any] | None = None
    tenant_id: str | None = None
    idempotency_key: str | None = None
    retry_of_job_id: str | None = None
    retry_item_indexes: list[int] | None = None
    budget_context: dict[str, Any] | None = None
    model_policy_overlay: RuntimeModelPolicyOverlay | None | _UnsetModelPolicyOverlay = field(
        default=_UNSET_MODEL_POLICY_OVERLAY,
        repr=False,
    )
    runtime_scope_snapshot: RuntimeScopeSnapshot | None | _UnsetRuntimeScopeSnapshot = field(
        default=_UNSET_RUNTIME_SCOPE_SNAPSHOT,
        repr=False,
    )

    def to_json(self) -> str:
        payload = {
            "operation": self.operation,
            "config": self.config or {},
            "tenant_id": self.tenant_id,
            "idempotency_key": self.idempotency_key,
        }
        if not isinstance(self.model_policy_overlay, _UnsetModelPolicyOverlay):
            if self.model_policy_overlay is not None and not isinstance(
                self.model_policy_overlay, RuntimeModelPolicyOverlay
            ):
                raise TypeError("model_policy_overlay must be RuntimeModelPolicyOverlay or None")
            payload["model_policy_overlay"] = (
                self.model_policy_overlay.to_payload() if self.model_policy_overlay is not None else None
            )
        if not isinstance(self.runtime_scope_snapshot, _UnsetRuntimeScopeSnapshot):
            if self.runtime_scope_snapshot is not None and not isinstance(
                self.runtime_scope_snapshot, RuntimeScopeSnapshot
            ):
                raise TypeError("runtime_scope_snapshot must be RuntimeScopeSnapshot or None")
            payload["runtime_scope_snapshot"] = (
                self.runtime_scope_snapshot.to_payload() if self.runtime_scope_snapshot is not None else None
            )
        if self.retry_of_job_id is not None:
            payload["retry_of_job_id"] = self.retry_of_job_id
        if self.retry_item_indexes is not None:
            payload["retry_item_indexes"] = self.retry_item_indexes
        if self.budget_context is not None:
            payload["budget_context"] = self.budget_context
        return json.dumps(payload)


@dataclass(frozen=True)
class PendingJobItem:
    """One resumable batch item row that still needs worker execution."""

    index: int
    data: dict[str, Any]


@dataclass(frozen=True)
class BatchJobOwnership:
    """Authority for exactly one local processing attempt."""

    job_id: str
    token: UUID
    generation: int
    owner_id: str
    lease_expires_at: datetime
    # Hints projected by the claim UPDATE, never authority: native resume
    # re-locks and validates the current slot and exact claim before writing.
    has_native_event_wait: bool = False
    native_event_binding_id: str | None = None
    admitted_runtime_identity: dict[str, Any] | None = field(default=None, compare=False, repr=False)
    # Shared only by this attempt's executor/tool tasks. It is an I/O hint;
    # every checkpoint write still revalidates the actual PG claim and slot.
    native_wait_registered: asyncio.Event = field(default_factory=asyncio.Event, compare=False, repr=False)
    approval_wait_id: str | None = None
    approval_wait_call_id: str | None = None
    operation: str | None = None
    tool_call_id: str | None = None
    tool_replay_policy: str | None = None
    failed_attempts: int = 0
    monotonic_deadline: float = field(default=0.0, compare=False, repr=False)


_current_job_claim: contextvars.ContextVar[BatchJobOwnership | None] = contextvars.ContextVar(
    "batch_job_claim", default=None
)


def current_job_claim() -> BatchJobOwnership | None:
    """The processing claim of the background job whose runner the current task executes."""
    return _current_job_claim.get()


@contextmanager
def job_claim_scope(ownership: BatchJobOwnership | None) -> Iterator[None]:
    """Bind generated-output authority; independently fenced input uses no issuer."""
    token = _current_job_claim.set(ownership)
    try:
        yield
    finally:
        _current_job_claim.reset(token)


@dataclass(frozen=True)
class ProviderPollOwnership:
    """Authority for exactly one external-provider polling attempt."""

    job_id: str
    token: UUID
    generation: int
    owner_id: str
    lease_expires_at: datetime
    monotonic_deadline: float = field(default=0.0, compare=False, repr=False)


@dataclass(frozen=True)
class SubmittedProviderJobClaim:
    """One submitted provider job plus its durable polling authority."""

    job: dict[str, Any]
    ownership: ProviderPollOwnership


class BatchJobClaimLost(RuntimeError):
    """Raised before a stale worker can mutate job or item state."""


class BatchJobAlreadyExists(RuntimeError):
    """Raised when claimed creation loses an idempotency or ID race."""


class BatchJobDeletionConflict(RuntimeError):
    """A job is not safely deletable under its current persisted state."""


class RetryProcessingOutcome(StrEnum):
    """Result of a fenced processing retry decision."""

    REQUEUED = "requeued"
    EXHAUSTED = "exhausted"
    CLAIM_LOST = "claim_lost"


_Claim = TypeVar("_Claim", BatchJobOwnership, ProviderPollOwnership)
_WorkResult = TypeVar("_WorkResult")


async def monitor_job_lease(
    ownership: _Claim,
    refresh: Callable[[_Claim], Awaitable[_Claim | None]],
    *,
    label: str,
    interval_seconds: float,
    stop: asyncio.Event | None = None,
) -> _Claim | None:
    """Return the last claim when its row no longer renews, or None on an orderly stop."""
    if interval_seconds <= 0:
        raise ValueError("Lease heartbeat interval must be positive")
    while True:
        remaining = ownership.monotonic_deadline - time.monotonic()
        if remaining <= 0:
            raise BatchJobClaimLost(f"{label} lease could not be verified for batch job {ownership.job_id}")
        wait = min(interval_seconds, remaining)
        if stop is None:
            await asyncio.sleep(wait)
        else:
            try:
                await asyncio.wait_for(stop.wait(), timeout=wait)
                return None
            except TimeoutError:
                pass
        remaining = ownership.monotonic_deadline - time.monotonic()
        if remaining <= 0:
            raise BatchJobClaimLost(f"{label} lease could not be verified for batch job {ownership.job_id}")
        try:
            async with asyncio.timeout(remaining):
                renewed = await refresh(ownership)
        except Exception as exc:  # noqa: BLE001 - only retry storage failures within the verified lease
            if time.monotonic() >= ownership.monotonic_deadline:
                raise BatchJobClaimLost(
                    f"{label} lease could not be verified for batch job {ownership.job_id}"
                ) from exc
            logger.warning(
                f"{label} lease refresh failed before persisted expiry",
                event=f"batch_job_{label.lower().replace(' ', '_')}_lease_refresh_failed",
                data={"job_id": ownership.job_id, "error_type": type(exc).__name__},
            )
            continue
        if renewed is None:
            return ownership
        ownership = renewed


async def _run_with_job_lease(
    awaitable: Awaitable[_WorkResult],
    ownership: _Claim,
    refresh: Callable[[_Claim], Awaitable[_Claim | None]],
    *,
    label: str,
    interval_seconds: float,
) -> _WorkResult:
    work = asyncio.ensure_future(awaitable)
    heartbeat = asyncio.create_task(
        monitor_job_lease(ownership, refresh, label=label, interval_seconds=interval_seconds)
    )
    try:
        # Reject stale admission before yielding control to the work task.
        if interval_seconds <= 0:
            raise ValueError("Lease heartbeat interval must be positive")
        if ownership.monotonic_deadline <= time.monotonic():
            raise BatchJobClaimLost(f"{label} lease could not be verified for batch job {ownership.job_id}")
        done, _ = await asyncio.wait({work, heartbeat}, return_when=asyncio.FIRST_COMPLETED)
        if work in done:
            return await work
        await heartbeat
        raise BatchJobClaimLost(f"{label} claim lost for batch job {ownership.job_id}")
    finally:
        await cancel_and_drain((work, heartbeat))


async def run_with_processing_lease(
    awaitable: Awaitable[_WorkResult],
    ownership: BatchJobOwnership,
    *,
    interval_seconds: float = 30.0,
) -> _WorkResult:
    return await _run_with_job_lease(
        awaitable, ownership, refresh_processing_lease, label="Processing", interval_seconds=interval_seconds
    )


async def run_with_provider_poll_lease(
    awaitable: Awaitable[_WorkResult],
    ownership: ProviderPollOwnership,
    *,
    interval_seconds: float = PROVIDER_POLL_HEARTBEAT_INTERVAL_SECONDS,
) -> _WorkResult:
    return await _run_with_job_lease(
        awaitable, ownership, refresh_provider_poll_lease, label="Provider poll", interval_seconds=interval_seconds
    )


def _ownership_params(ownership: BatchJobOwnership) -> dict[str, Any]:
    if not isinstance(ownership, BatchJobOwnership):
        raise TypeError("A BatchJobOwnership returned by mark_processing is required")
    return {"job_id": ownership.job_id, "claim_token": ownership.token}


def _provider_poll_ownership_params(ownership: ProviderPollOwnership) -> dict[str, Any]:
    if not isinstance(ownership, ProviderPollOwnership):
        raise TypeError("A ProviderPollOwnership returned by claim_submitted_provider_jobs is required")
    return {"job_id": ownership.job_id, "provider_poll_token": ownership.token}


def _ownership_from_row(row: Any, request_started: float) -> BatchJobOwnership:
    mapping = row._mapping
    return BatchJobOwnership(
        job_id=str(mapping["id"]),
        token=UUID(str(mapping["claim_token"])),
        generation=int(mapping["claim_generation"]),
        owner_id=str(mapping["claim_owner_id"]),
        lease_expires_at=mapping["lease_expires_at"],
        monotonic_deadline=request_started + (mapping["lease_expires_at"] - mapping["heartbeat_at"]).total_seconds(),
        approval_wait_id=mapping["approval_wait_id"],
        approval_wait_call_id=mapping["approval_wait_call_id"],
        operation=mapping["operation"],
        tool_call_id=mapping["tool_call_id"],
        tool_replay_policy=mapping["tool_replay_policy"],
        failed_attempts=mapping["failed_attempts"],
        has_native_event_wait=mapping["has_native_event_wait"],
        native_event_binding_id=mapping["native_event_binding_id"],
        admitted_runtime_identity=mapping["admitted_runtime_identity"],
    )


def _provider_poll_ownership_from_mapping(mapping: Any, request_started: float) -> ProviderPollOwnership:
    return ProviderPollOwnership(
        job_id=str(mapping["id"]),
        token=UUID(str(mapping["provider_poll_token"])),
        generation=int(mapping["provider_poll_generation"]),
        owner_id=str(mapping["provider_poll_owner_id"]),
        lease_expires_at=mapping["provider_poll_lease_expires_at"],
        monotonic_deadline=request_started + PROVIDER_POLL_LEASE_SECONDS,
    )


def _owned_mutation_applied(result: Any, ownership: BatchJobOwnership, mutation: str) -> bool:
    applied = (result.rowcount or 0) > 0
    if not applied:
        logger.warning(
            "Rejected batch mutation after processing ownership was lost",
            event="batch_job_claim_lost",
            data={
                "job_id": ownership.job_id,
                "claim_generation": ownership.generation,
                "claim_owner_id": ownership.owner_id,
                "mutation": mutation,
            },
        )
    return applied


def _provider_poll_mutation_applied(result: Any, ownership: ProviderPollOwnership, mutation: str) -> bool:
    applied = (result.rowcount or 0) > 0
    if not applied:
        logger.warning(
            "Rejected provider poll mutation after ownership was lost",
            event="batch_job_provider_poll_claim_lost",
            data={
                "job_id": ownership.job_id,
                "provider_poll_generation": ownership.generation,
                "provider_poll_owner_id": ownership.owner_id,
                "mutation": mutation,
            },
        )
    return applied


STALE_ASYNC_RECOVERY_EXHAUSTED_ERROR = (
    "Stale async recovery exhausted; automatic replay stopped to avoid repeated side effects"
)

PROCESS_CLAIM_OWNER_ID = f"{socket.gethostname()}:{os.getpid()}:{uuid4()}"
PROVIDER_POLL_OWNER_ID = f"{socket.gethostname()}:{os.getpid()}:provider-poll:{uuid4()}"


@dataclass(frozen=True)
class _StaleAsyncRecoveryCandidate:
    """Parsed stale job plus its persisted item state for one recovery batch."""

    job_id: str
    total_items: int
    started_at: datetime
    metadata: dict[str, Any]
    config: dict[str, Any]
    item_count: int
    last_item_processed_at: datetime | None
    response_item_rows: list[Any]
    status: str | None
    error: str | None
    abandonment_reason: str = "lease_expired"

    def execution_call(self) -> tuple[str, str] | None:
        """Return ``(tool_call_id, request part id)`` for a job whose execution row lives in a conversation."""
        tool_call_id = self.config.get("tool_call_id")
        conversation_id = self.config.get("conversation_id")
        if not isinstance(tool_call_id, str) or not tool_call_id.strip():
            return None
        if not isinstance(conversation_id, str) or not conversation_id:
            return None
        return tool_call_id.strip(), build_execution_part_id(conversation_id, tool_call_id.strip())


def parse_job_metadata(job: dict[str, Any]) -> dict[str, Any]:
    """Parse persisted job metadata into a dict."""
    metadata = job.get("metadata")
    if isinstance(metadata, str):
        metadata = json.loads(metadata)
    if not isinstance(metadata, dict):
        raise ValueError("Job metadata is missing or invalid.")
    return metadata


SUB_AGENT_ASYNC_JOB_ID_PREFIX = "sub_agent"
TOOL_ASYNC_JOB_ID_PREFIX = "tool"


def async_job_id(job_id_prefix: str, conversation_id: str, tool_call_id: str) -> str:
    """Compose the deterministic background job id for a non-blocking dispatch.

    The job id is the dispatch role prefix plus the call's request-row id, so the dispatcher, the resume path, root
    cancellation, and a running child (which knows its conversation and its own ``call_id``) all resolve the same row
    without a lookup table. Providers repeat tool-call ids across conversations, so the id is scoped by conversation
    exactly like ``build_execution_part_id``. It is also the job's cancellation-registry handle.
    """
    return f"{job_id_prefix}_{build_execution_part_id(conversation_id, tool_call_id)}"


def sub_agent_async_job_id(conversation_id: str, tool_call_id: str) -> str:
    """Resolve a running sub-agent's own background job id from its conversation and call id."""
    return async_job_id(SUB_AGENT_ASYNC_JOB_ID_PREFIX, conversation_id, tool_call_id)


def public_async_job_status(value: Any, *, default: str = "unknown") -> str:
    """Return the public async-job status label used by agent-facing APIs."""
    status = str(value or default)
    if status == "processing":
        return "running"
    return status


def is_terminal_async_job_status(value: Any) -> bool:
    return str(value or "") in ASYNC_JOB_TERMINAL_STATUSES


def is_running_async_job_status(value: Any) -> bool:
    return str(value or "") in ASYNC_JOB_RUNNING_STATUSES


def validate_async_job_access(
    job: dict[str, Any],
    current_user_id: str | None,
    *,
    required_operation: str | None = None,
    expected_agent_id: str | None = None,
    expected_conversation_id: str | None = None,
    required_config_fields: Iterable[str] = (),
) -> dict[str, Any]:
    """Validate that a job is a supported async task visible to the current user.

    Pass ``expected_agent_id`` for the parent-side direction (the dispatching
    agent owns the job and must match ``config.agent_id``). For the child-side
    direction the running sub-agent legitimately is *not* the job's
    ``config.agent_id`` (that is the parent that delegated it) — those callers
    omit ``expected_agent_id`` and prove ownership another way (by deriving the
    job id from their own ``call_id``), relying on the conversation + operation
    checks here.
    """
    metadata = parse_job_metadata(job)
    operation = metadata.get("operation")
    if operation not in ASYNC_JOB_OPERATIONS:
        raise ValueError(f"Job is not a supported background async run (operation={operation!r}).")
    if required_operation is not None and operation != required_operation:
        raise ValueError(f"Background task is not a {required_operation!r} run (operation={operation!r}).")

    owner_id = job.get("created_by_user_id")
    if not current_user_id or owner_id != current_user_id:
        raise PermissionError("Background task does not belong to the current user.")
    config = metadata.get("config") if isinstance(metadata.get("config"), dict) else {}
    for field_name in required_config_fields:
        value = config.get(field_name)
        if not isinstance(value, str) or not value or value != value.strip():
            raise PermissionError(f"Background task is missing required metadata: {field_name}.")
    job_agent_id = config.get("agent_id")
    if expected_agent_id and (
        not isinstance(job_agent_id, str) or not job_agent_id or job_agent_id != expected_agent_id
    ):
        raise PermissionError("Background task does not belong to the current agent.")
    job_conversation_id = config.get("conversation_id")
    if expected_conversation_id and (
        not isinstance(job_conversation_id, str)
        or not job_conversation_id
        or job_conversation_id != expected_conversation_id
    ):
        raise PermissionError("Background task does not belong to the current conversation.")
    return metadata


async def create_job(
    job_id: str,
    user_id: str | None,
    items: Iterable[dict[str, Any]],
    metadata: JobMetadata,
    *,
    run_after: datetime | None = None,
    retry_failed: bool = False,
) -> dict[str, Any] | None:
    """Insert a job row and associated items as an upsert.

    Returns the pre-existing job's status row when ``job_id`` was already
    present (no new row written, items untouched), or ``None`` when this call
    created or explicitly requeued the job. Lets callers detect a re-dispatch of the same logical job
    without a separate ``get_status`` round trip.
    """
    db = await get_database()
    async with db.async_session_factory() as session:
        try:
            existing = await create_job_in_session(
                session,
                job_id=job_id,
                user_id=user_id,
                items=items,
                metadata=metadata,
                run_after=run_after,
                retry_failed=retry_failed,
            )
            await session.commit()
            return existing
        except Exception:
            await session.rollback()
            raise


_INSERT_JOB_HEADER = sa.text("""
    INSERT INTO batch_jobs (
        id, created_by_user_id, status, total_items, processed_items, metadata, created_at, run_after, started_at
    ) VALUES (
        :job_id, :user_id, :status, :total, 0, :metadata, statement_timestamp(), :run_after, NULL
    )
    ON CONFLICT (id) DO NOTHING
    RETURNING id
""")


async def create_maintenance_job_on_connection(connection: Any, *, job_id: str, metadata: JobMetadata) -> None:
    """Create a fresh empty cleanup job inside an owned asyncpg mutation transaction."""
    if metadata.operation != "kb_object_purge":
        raise ValueError("This transaction seam only supports code-owned KB object cleanup")
    from framework.database.connection import require_resolved_tenant_name

    if metadata.tenant_id != require_resolved_tenant_name():
        raise ValueError("Maintenance job tenant differs from its transaction")
    values = {
        "job_id": job_id,
        "user_id": None,
        "status": "queued",
        "total": 0,
        "metadata": metadata.to_json(),
        "run_after": None,
    }
    compiled = _INSERT_JOB_HEADER.compile(dialect=asyncpg_dialect())
    assert compiled.positiontup is not None
    inserted = await connection.fetchval(str(compiled), *(values[name] for name in compiled.positiontup))
    if inserted is None:
        raise ValueError("Maintenance job identity is already in use")


async def create_job_in_session(
    session: Any,
    *,
    job_id: str,
    user_id: str | None,
    items: Iterable[dict[str, Any]],
    metadata: JobMetadata,
    run_after: datetime | None = None,
    retry_failed: bool = False,
    conversation_input: ConversationPartData | None = None,
) -> dict[str, Any] | None:
    """Insert a job row using the caller's transaction."""
    item_list = list(items)
    metadata_payload = json.loads(metadata.to_json())
    if "_writer_intents" in metadata_payload:
        raise ValueError("Job metadata cannot supply private writer intents")
    metadata_json = json.dumps(metadata_payload)

    if metadata.operation == "evaluation_run":
        config = metadata_payload.get("config")
        if not isinstance(config, dict) or not isinstance(config.get("run_id"), str) or not config["run_id"]:
            raise ValueError("An evaluation_run job requires config.run_id")

    if conversation_input is not None:
        from framework.services.response_write_fences import fence_run_admission_in_session

        config = metadata_payload["config"]
        previous = (
            await session.execute(
                sa.text("SELECT id, created_by_user_id, status, metadata FROM batch_jobs WHERE id=:id FOR UPDATE"),
                {"id": config.get("continued_from_task_id")},
            )
        ).first()
        if previous is None or metadata.operation != "sub_agent_async":
            raise ValueError("Conversation input requires its existing delegated recipient")
        previous_config = previous.metadata["config"]
        if (
            previous.created_by_user_id != user_id
            or previous.metadata["tenant_id"] != metadata.tenant_id
            or metadata.tenant_id != get_current_tenant()
            or previous.metadata["operation"] != metadata.operation
            or any(previous_config[key] != config[key] for key in ("agent_id", "conversation_id", "tool_name"))
            or previous_config.get("delegation_task_id", previous.id) != config["delegation_task_id"]
            or not (previous.status in {"completed", "failed"} or previous_config.get("input_closed") is True)
            or conversation_input.part_type != "user"
            or conversation_input.id != config["message_id"]
            or conversation_input.conversation_id != config["conversation_id"]
            or conversation_input.content != config["continuation_message"]
            or conversation_input.parent_call_id != config["tool_call_id"]
            or conversation_input.root_call_id != config["root_call_id"]
        ):
            raise ValueError("Conversation input does not match its owned recipient and next turn")
        await fence_run_admission_in_session(session, conversation_input.conversation_id)
    elif metadata.operation in {"sub_agent_async", "tool_async"} or (
        metadata.operation == "decision" and metadata_payload["config"].get("conversation_id") is not None
    ):
        from framework.services.conversation_root_turn_service import check_current_root_turn, current_root_turn
        from framework.services.response_write_fences import fence_generated_writer_in_session

        check_current_root_turn()
        if current_root_turn() is not None or current_job_claim() is not None:
            config = metadata_payload["config"]
            conversation_id = config.get("conversation_id")
            if not isinstance(conversation_id, str) or not conversation_id:
                raise ValueError("Generated async dispatch requires its conversation_id")
            await fence_generated_writer_in_session(
                session,
                conversation_id,
                call_id=config.get("tool_call_id"),
                root_call_id=config.get("root_call_id"),
                parent_call_id=config.get("parent_call_id"),
                required=True,
            )

    inserted = await session.execute(
        _INSERT_JOB_HEADER,
        {
            "job_id": job_id,
            "user_id": user_id,
            "status": "queued",
            "total": len(item_list),
            "metadata": metadata_json,
            "run_after": run_after,
        },
    )
    if inserted.first() is None:
        existing = await session.execute(
            sa.text(
                """
                SELECT id, created_by_user_id, status,
                       total_items, processed_items, created_at,
                       run_after, started_at, claim_started_at, heartbeat_at,
                       lease_expires_at, completed_at, error, metadata
                FROM batch_jobs
                WHERE id = :job_id
                """  # noqa: S608  # QRY-5: only the literal ` FOR UPDATE` is appended, chosen by the `retry_failed` bool
                + (" FOR UPDATE" if retry_failed else "")
            ),
            {"job_id": job_id},
        )
        row = existing.first()
        if row is None:
            return None
        existing_job = dict(row._mapping)
        existing_metadata: Any = existing_job.get("metadata")
        if (
            retry_failed
            or "model_policy_overlay" in metadata_payload
            or "budget_context" in metadata_payload
            or "runtime_scope_snapshot" in metadata_payload
        ):
            if isinstance(existing_metadata, str):
                existing_metadata = json.loads(existing_metadata)
            if not isinstance(existing_metadata, dict):
                raise ValueError("Existing queued job metadata must be a JSON object")
        if "model_policy_overlay" in metadata_payload and (
            existing_metadata.get("model_policy_overlay", _UNSET_MODEL_POLICY_OVERLAY)
            != metadata_payload["model_policy_overlay"]
        ):
            raise ValueError("An existing queued job has a different model_policy_overlay and cannot be reused safely")
        if "budget_context" in metadata_payload and (
            "budget_context" not in existing_metadata
            or existing_metadata["budget_context"] != metadata_payload["budget_context"]
        ):
            raise ValueError("An existing queued job has a different budget_context and cannot be reused safely")
        if "runtime_scope_snapshot" in metadata_payload and (
            "runtime_scope_snapshot" not in existing_metadata
            or existing_metadata["runtime_scope_snapshot"] != metadata_payload["runtime_scope_snapshot"]
        ):
            raise ValueError(
                "An existing queued job has a different runtime_scope_snapshot and cannot be reused safely"
            )
        if retry_failed and existing_job["status"] == "failed":
            if (
                existing_job["created_by_user_id"] != user_id
                or existing_metadata.get("operation") != metadata.operation
                or existing_metadata.get("config") != metadata_payload["config"]
                or existing_metadata.get("idempotency_key") != metadata.idempotency_key
            ):
                raise ValueError("Cannot retry a failed job with different ownership or request parameters")
            await reset_failed_job_to_queued_in_session(
                session, job_id=job_id, user_id=user_id, items=item_list, metadata=metadata
            )
            return None
        return existing_job

    item_insert = sa.text(
        """
        INSERT INTO batch_job_items (
            job_id,
            item_index,
            item_data,
            status
        ) VALUES (
            :job_id,
            :index,
            :data,
            'pending'
        )
        ON CONFLICT (job_id, item_index) DO NOTHING
        """
    )
    for chunk_start, item_chunk in enumerate(_chunked(item_list, JOB_ITEM_WRITE_CHUNK_SIZE)):
        item_params = [
            {
                "job_id": job_id,
                "index": chunk_start * JOB_ITEM_WRITE_CHUNK_SIZE + offset,
                "data": json.dumps(item),
            }
            for offset, item in enumerate(item_chunk)
        ]
        await session.execute(
            item_insert,
            item_params,
        )
    return None


async def create_claimed_job(
    job_id: str,
    user_id: str | None,
    items: Iterable[dict[str, Any]],
    metadata: JobMetadata,
) -> BatchJobOwnership:
    """Create and claim a self-managed job before it becomes externally visible."""
    db = await get_database()
    async with db.async_session_factory() as session:
        try:
            existing = await create_job_in_session(
                session,
                job_id=job_id,
                user_id=user_id,
                items=items,
                metadata=metadata,
            )
            if existing is not None:
                raise BatchJobAlreadyExists(f"Batch job {job_id!r} already exists")

            ownership = await claim_job_in_session(session, job_id)
            if ownership is None:
                raise BatchJobAlreadyExists(f"Batch job {job_id!r} could not be claimed")
            await session.commit()
            return ownership
        except IntegrityError as exc:
            await session.rollback()
            if metadata.idempotency_key is not None:
                existing = await find_job_by_idempotency_key(
                    user_id=user_id,
                    tenant_id=metadata.tenant_id,
                    idempotency_key=metadata.idempotency_key,
                )
                if existing is not None:
                    raise BatchJobAlreadyExists(f"Batch job {existing['id']!r} already exists") from exc
            raise
        except Exception:
            await session.rollback()
            raise


async def reset_failed_job_to_queued_in_session(
    session: Any,
    *,
    job_id: str,
    user_id: str | None,
    items: Iterable[dict[str, Any]],
    metadata: JobMetadata,
) -> bool:
    """Reset a deterministic failed job so replaying the same external event retries it."""
    item_list = list(items)
    metadata_payload = json.loads(metadata.to_json())
    if "_writer_intents" in metadata_payload:
        raise ValueError("Job metadata cannot supply private writer intents")
    metadata_json = json.dumps(metadata_payload)
    result = await session.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET created_by_user_id = :user_id,
                status = 'queued',
                total_items = :total,
                processed_items = 0,
                metadata = CAST(:metadata AS jsonb) || CASE
                    WHEN metadata ? '_writer_intents'
                    THEN jsonb_build_object('_writer_intents', metadata->'_writer_intents')
                    ELSE '{}'::jsonb END,
                started_at = NULL,
                completed_at = NULL,
                error = NULL,
                failed_attempts = 0,
                claim_token = NULL,
                claim_started_at = NULL,
                lease_expires_at = NULL,
                heartbeat_at = NULL,
                abandonment_reason = NULL
            WHERE id = :job_id
              AND status = 'failed'
            RETURNING id
            """
        ),
        {
            "job_id": job_id,
            "user_id": user_id,
            "total": len(item_list),
            "metadata": metadata_json,
        },
    )
    if result.first() is None:
        return False

    await session.execute(sa.text("DELETE FROM batch_job_items WHERE job_id = :job_id"), {"job_id": job_id})
    item_insert = sa.text(
        """
        INSERT INTO batch_job_items (
            job_id,
            item_index,
            item_data,
            status
        ) VALUES (
            :job_id,
            :index,
            :data,
            'pending'
        )
        """
    )
    for chunk_start, item_chunk in enumerate(_chunked(item_list, JOB_ITEM_WRITE_CHUNK_SIZE)):
        item_params = [
            {
                "job_id": job_id,
                "index": chunk_start * JOB_ITEM_WRITE_CHUNK_SIZE + offset,
                "data": json.dumps(item),
            }
            for offset, item in enumerate(item_chunk)
        ]
        await session.execute(item_insert, item_params)
    return True


async def reset_failed_job_to_queued(
    *,
    job_id: str,
    user_id: str | None,
    items: Iterable[dict[str, Any]],
    metadata: JobMetadata,
) -> bool:
    db = await get_database()
    async with db.async_session_factory() as session:
        try:
            reset = await reset_failed_job_to_queued_in_session(
                session,
                job_id=job_id,
                user_id=user_id,
                items=items,
                metadata=metadata,
            )
            await session.commit()
            return reset
        except Exception:
            await session.rollback()
            raise


def parse_metadata_dict(metadata: Any) -> dict[str, Any] | None:
    """Coerce a stored job-metadata column into a dict, or None if absent.

    Accepts either the already-decoded JSONB dict that PostgreSQL returns
    or a JSON string (e.g. from drivers/connectors that hand back raw
    text). Anything that isn't a JSON-encoded dict-shaped value becomes
    `None`. A malformed JSON string raises `json.JSONDecodeError` — that
    indicates corruption in the `batch_jobs.metadata` column and must
    surface loudly rather than be papered over.
    """
    if isinstance(metadata, str):
        if not metadata:
            return None
        metadata = json.loads(metadata)
    return metadata if isinstance(metadata, dict) else None


def _decode_json_column(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


async def _fetch_serialized_items(session, job_id: str) -> list[dict[str, Any]]:
    result = await session.execute(
        sa.text(
            """
            SELECT item_data
            FROM batch_job_items
            WHERE job_id = :job_id
            ORDER BY item_index
            """
        ),
        {"job_id": job_id},
    )
    items: list[dict[str, Any]] = []
    for row in result.fetchall():
        item_data = row.item_data if isinstance(row.item_data, dict) else json.loads(row.item_data)
        items.append(item_data)
    return items


async def _attach_request_payload(session, job: dict[str, Any]) -> dict[str, Any]:
    metadata = parse_metadata_dict(job.get("metadata")) or {}
    config = metadata.get("config") if isinstance(metadata.get("config"), dict) else {}
    request_payload = dict(config)
    if "items" not in request_payload:
        request_payload["items"] = await _fetch_serialized_items(session, str(job["id"]))
    job["metadata"] = metadata
    job["request_payload"] = request_payload
    return job


async def get_pending_items(
    job_id: str, limit: int | None = None, *, after_index: int | None = None
) -> list[PendingJobItem]:
    """Fetch items that still need execution for a resumable batch job.

    ``after_index`` skips items at or below that index, which a worker has already taken in index order.
    """
    db = await get_database()
    async with db.async_session_factory() as session:
        limit_clause = "LIMIT :limit" if limit is not None else ""
        after_clause = "AND item_index > :after_index" if after_index is not None else ""
        params: dict[str, Any] = {"job_id": job_id}
        if limit is not None:
            params["limit"] = limit
        if after_index is not None:
            params["after_index"] = after_index
        result = await session.execute(
            sa.text(
                f"""
                SELECT item_index, item_data
                FROM batch_job_items
                WHERE job_id = :job_id
                  AND status IN ('pending', 'processing')
                  {after_clause}
                ORDER BY item_index
                {limit_clause}
                """  # noqa: S608  # QRY-5: `after_clause`/`limit_clause` are literals picked by None checks; values bind as :after_index/:limit
            ),
            params,
        )
        items: list[PendingJobItem] = []
        for row in result.fetchall():
            item_data = row.item_data if isinstance(row.item_data, dict) else json.loads(row.item_data)
            items.append(PendingJobItem(index=int(row.item_index), data=item_data))
        return items


async def get_failed_items(job_id: str, limit: int | None = None) -> list[PendingJobItem]:
    """Fetch failed items from a completed or partially completed batch for retry."""
    db = await get_database()
    async with db.async_session_factory() as session:
        limit_clause = "LIMIT :limit" if limit is not None else ""
        params: dict[str, Any] = {"job_id": job_id}
        if limit is not None:
            params["limit"] = limit
        result = await session.execute(
            sa.text(
                f"""
                SELECT item_index, item_data
                FROM batch_job_items
                WHERE job_id = :job_id
                  AND status = 'failed'
                ORDER BY item_index
                {limit_clause}
                """  # noqa: S608  # QRY-5: `limit_clause` is a literal picked by a None check; the value binds as :limit
            ),
            params,
        )
        items: list[PendingJobItem] = []
        for row in result.fetchall():
            item_data = row.item_data if isinstance(row.item_data, dict) else json.loads(row.item_data)
            items.append(PendingJobItem(index=int(row.item_index), data=item_data))
        return items


async def find_job_by_idempotency_key(
    *,
    user_id: str | None,
    tenant_id: str | None,
    idempotency_key: str,
) -> dict[str, Any] | None:
    """Find an existing job for a submitter/idempotency key."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT id, created_by_user_id, status,
                       total_items, processed_items, created_at,
                       started_at, claim_started_at, heartbeat_at,
                       lease_expires_at, completed_at, error, metadata
                FROM batch_jobs
                WHERE COALESCE(created_by_user_id, '') = COALESCE(:user_id, '')
                  AND COALESCE(metadata->>'tenant_id', '') = COALESCE(:tenant_id, '')
                  AND metadata->>'idempotency_key' = :idempotency_key
                ORDER BY created_at ASC
                LIMIT 1
                """
            ),
            {"user_id": user_id, "tenant_id": tenant_id, "idempotency_key": idempotency_key},
        )
        row = result.first()
        return dict(row._mapping) if row else None


async def mark_processing(job_id: str) -> BatchJobOwnership | None:
    """Atomically claim a queued job for one fenced processing attempt."""
    db = await get_database()
    async with db.async_session_factory() as session:
        ownership = await claim_job_in_session(session, job_id)
        await session.commit()
        if ownership is None:
            safe_increment("batch.job.claim_not_acquired", include_tenant=False)
        return ownership


async def fail_queued_job_if_generation_in_session(
    session: Any, *, job_id: str, claim_generation: int, error: str
) -> bool:
    """Fail a queued job generation and its unfinished items in the caller's transaction."""
    if type(claim_generation) is not int or claim_generation < 0:
        raise ValueError("claim_generation must be non-negative")
    now = datetime.now(timezone.utc)
    result = await session.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET status = 'failed',
                processed_items = total_items,
                error = :error,
                completed_at = :now,
                claim_token = NULL,
                claim_started_at = NULL,
                claim_owner_id = NULL,
                lease_expires_at = NULL,
                heartbeat_at = NULL
            WHERE id = :job_id
              AND status = 'queued'
              AND COALESCE(metadata->>'operation', '') NOT IN ('kb_purge', 'kb_object_purge', 'kb_legacy_extraction')
              AND claim_generation = :claim_generation
            """
        ),
        {"job_id": job_id, "claim_generation": claim_generation, "error": error, "now": now},
    )
    if (result.rowcount or 0) == 0:
        return False
    await session.execute(
        sa.text(
            """
            UPDATE batch_job_items
            SET status = 'failed',
                error = :error,
                processed_at = :now
            WHERE job_id = :job_id
              AND status IN ('pending', 'processing')
            """
        ),
        {"job_id": job_id, "error": error, "now": now},
    )
    return True


async def fail_queued_job_if_generation(*, job_id: str, claim_generation: int, error: str) -> bool:
    """Fail only the queued generation observed by a dispatching worker."""
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        return await fail_queued_job_if_generation_in_session(
            session,
            job_id=job_id,
            claim_generation=claim_generation,
            error=error,
        )


async def defer_queued_job_if_generation(*, job_id: str, claim_generation: int, delay_seconds: int) -> bool:
    """Delay a transient preclaim failure without spending attempts or changing ownership."""
    if type(claim_generation) is not int or claim_generation < 0:
        raise ValueError("claim_generation must be non-negative")
    if type(delay_seconds) is not int or delay_seconds <= 0:
        raise ValueError("delay_seconds must be positive")
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET run_after = statement_timestamp() + CAST(:delay_seconds AS double precision) * INTERVAL '1 second'
                WHERE id = :job_id AND status = 'queued' AND claim_generation = :claim_generation
                """
            ),
            {
                "job_id": job_id,
                "claim_generation": claim_generation,
                "delay_seconds": delay_seconds,
            },
        )
        return (result.rowcount or 0) > 0


async def fail_unfinished_job_if_stale(
    *,
    job_id: str,
    error: str,
    stale_after_seconds: float,
) -> bool:
    """Terminalize a queued or processing job whose owner missed its deadline."""
    if stale_after_seconds <= 0:
        raise ValueError("Stale job timeout must be positive")
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET status = 'failed',
                    processed_items = total_items,
                    completed_at = statement_timestamp(),
                    error = :error,
                    claim_token = NULL,
                    claim_started_at = NULL,
                    claim_owner_id = NULL,
                    lease_expires_at = NULL,
                    heartbeat_at = NULL,
                    abandonment_reason = 'deadline_expired'
                WHERE id = :job_id
                  AND status IN ('queued', 'processing')
                  AND COALESCE(started_at, created_at) < statement_timestamp()
                      - CAST(:stale_after_seconds AS double precision) * INTERVAL '1 second'
                """
            ),
            {"job_id": job_id, "stale_after_seconds": stale_after_seconds, "error": error},
        )
        await session.commit()
        return (result.rowcount or 0) > 0


async def claim_job_in_session(session: Any, job_id: str) -> BatchJobOwnership | None:
    """Issue the sole queued-to-processing ownership transition."""
    request_started = time.monotonic()
    result = await session.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET status = 'processing',
                started_at = statement_timestamp(),
                claim_token = :claim_token,
                claim_generation = claim_generation + 1,
                claim_started_at = statement_timestamp(),
                claim_owner_id = :claim_owner_id,
                lease_expires_at = statement_timestamp() + CASE
                    WHEN metadata->>'operation' IN """  # noqa: S608  # QRY-5: operation lists come from `_sql_string_set` over the fixed `_INTERNAL_WAKE_OPERATIONS`/`_ASYNC_JOB_OPERATIONS` sets
            + _sql_string_set(_INTERNAL_WAKE_OPERATIONS)
            + """ THEN INTERVAL '90 seconds'
                    WHEN metadata->>'operation' IN """
            + _ASYNC_JOB_OPERATIONS_SQL
            + """ THEN INTERVAL '900 seconds'
                    ELSE INTERVAL '1800 seconds'
                END,
                heartbeat_at = statement_timestamp(),
                abandonment_reason = NULL
            WHERE id = :job_id
              AND status = 'queued'
              AND (run_after IS NULL OR run_after <= statement_timestamp())
            RETURNING id, claim_token, claim_generation, claim_owner_id, lease_expires_at, heartbeat_at,
                      metadata->'config'->>'approval_wait_id' AS approval_wait_id,
                      metadata->'config'->>'tool_call_id' AS approval_wait_call_id,
                      COALESCE(metadata->'config' ? 'event_wait', false) AS has_native_event_wait,
                      metadata->'config'->'event_wait'->>'binding_id' AS native_event_binding_id,
                      metadata->'config'->'admitted_runtime_identity' AS admitted_runtime_identity,
                      metadata->>'operation' AS operation,
                      metadata->'config'->>'tool_call_id' AS tool_call_id,
                      metadata->'config'->>'tool_replay_policy' AS tool_replay_policy,
                      failed_attempts
            """
        ),
        {
            "job_id": job_id,
            "claim_token": uuid4(),
            "claim_owner_id": PROCESS_CLAIM_OWNER_ID,
        },
    )
    row = result.first()
    return _ownership_from_row(row, request_started) if row is not None else None


async def expire_stopped_dispatch_claim(*, job_id: str, claim_generation: int) -> bool:
    """Make only this process's stopped dispatch immediately eligible for normal recovery.

    Call after the producer and its heartbeat have unwound. Preserve item/result evidence so
    recovery can finish committed work instead of blindly replaying it.
    """
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs SET lease_expires_at = LEAST(lease_expires_at, clock_timestamp())
                WHERE id = :job_id AND status = 'processing'
                  AND claim_generation = :claim_generation
                  AND claim_owner_id = :claim_owner_id
                  AND claim_token IS NOT NULL
                RETURNING id
                """
            ),
            {
                "job_id": job_id,
                "claim_generation": claim_generation,
                "claim_owner_id": PROCESS_CLAIM_OWNER_ID,
            },
        )
        expired = result.scalar_one_or_none() is not None
        await session.commit()
        return expired


async def refresh_processing_lease(ownership: BatchJobOwnership) -> BatchJobOwnership | None:
    """Renew only the processing attempt identified by ``ownership``."""
    db = await get_database()
    request_started = time.monotonic()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET heartbeat_at = statement_timestamp(),
                    lease_expires_at = statement_timestamp()
                        + (lease_expires_at - heartbeat_at)
                WHERE id = :job_id
                  AND status = 'processing'
                  AND claim_token = :claim_token
                  AND lease_expires_at > clock_timestamp()
                RETURNING lease_expires_at, heartbeat_at
                """
            ),
            _ownership_params(ownership),
        )
        row = result.first()
        await session.commit()
        if row is None:
            return None
        expires_at, renewed_at = row
        return replace(
            ownership,
            lease_expires_at=expires_at,
            monotonic_deadline=request_started + (expires_at - renewed_at).total_seconds(),
        )


async def processing_attempt_finished(ownership: BatchJobOwnership) -> bool:
    """Whether the processing attempt identified by ``ownership`` itself settled the job."""
    db = await get_database()
    async with db.async_session_factory() as session:
        return bool(
            await session.scalar(
                sa.text(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM batch_jobs
                        WHERE id = :job_id
                          AND claim_generation = :claim_generation
                          AND status IN ('completed', 'failed', 'submission_unknown')
                    )
                    """
                ),
                {"job_id": ownership.job_id, "claim_generation": ownership.generation},
            )
        )


async def increment_child_message_wake_count_in_session(session: Any, job_id: str) -> int:
    """Reserve one child-to-parent wake inside the caller's publication transaction."""
    result = await session.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET metadata = jsonb_set(
                metadata,
                '{child_message_wakes}',
                to_jsonb(COALESCE((metadata->>'child_message_wakes')::int, 0) + 1),
                true
            )
            WHERE id = :job_id
            RETURNING (metadata->>'child_message_wakes')::int AS wakes
            """
        ),
        {"job_id": job_id},
    )
    wakes = result.scalar_one_or_none()
    if wakes is None:
        raise ValueError(f"Child-message wake budget has no task: {job_id}")
    return int(wakes)


async def mark_completed_in_session(session: Any, ownership: BatchJobOwnership) -> bool:
    """Complete a processing job in the caller's transaction while its claim is current."""
    result = await session.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET status = 'completed',
                completed_at = :now,
                claim_token = NULL,
                claim_started_at = NULL,
                lease_expires_at = NULL,
                heartbeat_at = NULL
            WHERE id = :job_id
              AND status = 'processing'
              AND claim_token = :claim_token
            RETURNING metadata
            """
        ),
        {**_ownership_params(ownership), "now": datetime.now(timezone.utc)},
    )
    if not _owned_mutation_applied(result, ownership, "complete"):
        return False
    completed = result.one()
    from framework.execution.completion_callback import enqueue_batch_completion

    await enqueue_batch_completion(session, ownership.job_id, completed.metadata, "completed")
    return True


async def mark_completed(ownership: BatchJobOwnership) -> bool:
    """Mark job as completed when still processing."""
    db = await get_database()
    async with db.async_session_factory() as session:
        completed = await mark_completed_in_session(session, ownership)
        await session.commit()
        return completed


async def mark_async_job_terminal_in_session(
    session: Any,
    *,
    ownership: BatchJobOwnership,
    status: str,
    producer_outcome: Literal["completed", "failed"] | None,
    error: str | None,
    completed_at: datetime | None = None,
) -> bool:
    """Mark an async job terminal inside the caller's transaction."""
    if status not in ASYNC_JOB_TERMINAL_STATUSES:
        raise ValueError(f"Unsupported async job terminal status: {status!r}")
    # The background lifecycle calls this only after closing and deregistering
    # its actual producer, with all terminal writes in this same transaction.
    if producer_outcome is not None:
        if producer_outcome not in {"completed", "failed"} or producer_outcome != status:
            raise ValueError("Producer seal must match its normal terminal outcome")
        from framework.services.response_write_fences import seal_job_writer_in_session

        await seal_job_writer_in_session(session, ownership, outcome=producer_outcome)
    now = completed_at or datetime.now(timezone.utc)
    result = await session.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET status = :status,
                completed_at = :completed_at,
                error = :error,
                claim_token = NULL,
                claim_started_at = NULL,
                lease_expires_at = NULL,
                heartbeat_at = NULL
            WHERE id = :job_id
              AND status = 'processing'
              AND claim_token = :claim_token
              AND claim_generation = :claim_generation
              AND claim_owner_id = :claim_owner_id
              AND lease_expires_at > clock_timestamp()
            """
        ),
        {
            **_ownership_params(ownership),
            "claim_generation": ownership.generation,
            "claim_owner_id": ownership.owner_id,
            "status": status,
            "completed_at": now,
            "error": error,
        },
    )
    return _owned_mutation_applied(result, ownership, f"terminal:{status}")


async def mark_failed_in_session(session: Any, ownership: BatchJobOwnership, error: str) -> bool:
    """Fail a processing job and its unfinished items in the caller's transaction."""
    from framework.knowledge.source_jobs import fail_source_job_in_session

    now = datetime.now(timezone.utc)
    result = await session.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET status = 'failed',
                processed_items = total_items,
                error = :error,
                completed_at = :now,
                claim_token = NULL,
                claim_started_at = NULL,
                claim_owner_id = NULL,
                lease_expires_at = NULL,
                heartbeat_at = NULL
            WHERE id = :job_id
              AND status = 'processing'
              AND claim_token = :claim_token
            RETURNING metadata
            """
        ),
        {**_ownership_params(ownership), "error": error, "now": now},
    )
    if not _owned_mutation_applied(result, ownership, "fail"):
        return False
    failed = result.one()
    await fail_source_job_in_session(session, job_id=ownership.job_id, error_message=error)
    await session.execute(
        sa.text(
            """
            UPDATE batch_job_items
            SET status = 'failed',
                error = :error,
                processed_at = :now
            WHERE job_id = :job_id
              AND status IN ('pending', 'processing')
            """
        ),
        {"job_id": ownership.job_id, "error": error, "now": now},
    )
    from framework.execution.completion_callback import enqueue_batch_completion

    await enqueue_batch_completion(session, ownership.job_id, failed.metadata, "failed")
    return True


async def mark_failed(ownership: BatchJobOwnership, error: str) -> bool:
    """Mark job as failed when still processing."""
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        return await mark_failed_in_session(session, ownership, error)


async def retry_processing_job(
    ownership: BatchJobOwnership,
    error: str,
    *,
    max_attempts: int,
    retry_backoff_seconds: int | None = None,
    normal_producer_outcome: Literal["deferred"] | None = None,
) -> RetryProcessingOutcome:
    """Move a processing job back to queued when it still has retry budget."""
    if max_attempts <= 0:
        raise ValueError("max_attempts must be positive")
    if retry_backoff_seconds is not None and retry_backoff_seconds <= 0:
        raise ValueError("retry_backoff_seconds must be positive")
    if normal_producer_outcome is not None and (
        normal_producer_outcome != "deferred" or not ownership.has_native_event_wait
    ):
        raise ValueError("Only an actual drained native producer can seal a controlled deferral")
    db = await get_database()
    now = datetime.now(timezone.utc)
    async with db.async_session_factory() as session:
        if normal_producer_outcome is not None:
            # This explicit call is made only after runner close and deregistration.
            # Decide the finite retry under the same claim lock as its seal/requeue.
            owned = (
                (
                    await session.execute(
                        sa.text("""
                    SELECT status = 'processing' AND claim_token = :claim_token
                           AND claim_generation = :claim_generation AND claim_owner_id = :claim_owner_id
                           AND lease_expires_at > clock_timestamp() AS owns_claim, failed_attempts
                    FROM batch_jobs WHERE id = :job_id FOR UPDATE
                """),
                        {
                            **_ownership_params(ownership),
                            "claim_generation": ownership.generation,
                            "claim_owner_id": ownership.owner_id,
                        },
                    )
                )
                .mappings()
                .one_or_none()
            )
            if owned is None or owned["owns_claim"] is not True:
                return RetryProcessingOutcome.CLAIM_LOST
            if owned["failed_attempts"] + 1 >= max_attempts:
                return RetryProcessingOutcome.EXHAUSTED
            from framework.services.response_write_fences import seal_job_writer_in_session

            await seal_job_writer_in_session(session, ownership, outcome="deferred")
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET status = 'queued',
                    started_at = NULL,
                    completed_at = NULL,
                    error = :error,
                    run_after = CASE
                        WHEN CAST(:retry_backoff_seconds AS integer) IS NULL THEN run_after
                        ELSE CAST(:retry_at AS timestamptz)
                            + (
                                CAST(:retry_backoff_seconds AS integer)
                                * (failed_attempts + 1)
                            ) * INTERVAL '1 second'
                    END,
                    failed_attempts = failed_attempts + 1,
                    claim_token = NULL,
                    claim_started_at = NULL,
                    lease_expires_at = NULL,
                    heartbeat_at = NULL,
                    metadata = COALESCE(metadata, '{}'::jsonb)
                        || jsonb_build_object('last_retry_at', CAST(:retry_at AS text))
                WHERE id = :job_id
                  AND status = 'processing'
                  AND claim_token = :claim_token
                  AND failed_attempts + 1 < :max_attempts
                  AND claim_generation = :claim_generation
                  AND claim_owner_id = :claim_owner_id
                  AND lease_expires_at > clock_timestamp()
                """
            ),
            {
                **_ownership_params(ownership),
                "error": error,
                "max_attempts": max_attempts,
                "claim_generation": ownership.generation,
                "claim_owner_id": ownership.owner_id,
                "retry_at": now,
                "retry_backoff_seconds": retry_backoff_seconds,
            },
        )
        if (result.rowcount or 0) > 0:
            await session.commit()
            return RetryProcessingOutcome.REQUEUED

        if normal_producer_outcome is not None:
            # A lease can expire while this transaction runs. No failed transition
            # may leave a producer seal committed without its actual requeue.
            await session.rollback()
            return RetryProcessingOutcome.CLAIM_LOST
        candidate = await session.execute(
            sa.text(
                """
                SELECT status = 'processing' AND claim_token = :claim_token
                       AND claim_generation = :claim_generation AND claim_owner_id = :claim_owner_id
                       AND lease_expires_at > clock_timestamp() AS owns_claim
                FROM batch_jobs
                WHERE id = :job_id
                FOR UPDATE
                """
            ),
            {
                **_ownership_params(ownership),
                "claim_generation": ownership.generation,
                "claim_owner_id": ownership.owner_id,
            },
        )
        row = candidate.mappings().one_or_none()
        await session.commit()
        if row is None or not row["owns_claim"]:
            return RetryProcessingOutcome.CLAIM_LOST
        return RetryProcessingOutcome.EXHAUSTED


async def defer_processing_job(
    ownership: BatchJobOwnership,
    error: str,
    *,
    delay_seconds: float,
) -> bool:
    """Return a processing job to the queue after a delay without consuming retry budget."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET status = 'queued',
                    started_at = NULL,
                    completed_at = NULL,
                    error = :error,
                    run_after = statement_timestamp() + CAST(:delay_seconds AS double precision) * INTERVAL '1 second',
                    claim_token = NULL,
                    claim_started_at = NULL,
                    lease_expires_at = NULL,
                    heartbeat_at = NULL
                WHERE id = :job_id
                  AND status = 'processing'
                  AND claim_token = :claim_token
                """
            ),
            {**_ownership_params(ownership), "error": error, "delay_seconds": delay_seconds},
        )
        await session.commit()
        return _owned_mutation_applied(result, ownership, "defer")


async def mark_provider_batch_submitted(
    ownership: BatchJobOwnership,
    provider_metadata: dict[str, Any],
) -> bool:
    """Move a locally claimed job into external provider ownership."""
    db = await get_database()
    provider_payload = dict(provider_metadata)
    provider_payload.setdefault("submitted_at", datetime.now(timezone.utc).isoformat())
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET status = 'submitted',
                    claim_token = NULL,
                    claim_started_at = NULL,
                    lease_expires_at = NULL,
                    heartbeat_at = NULL,
                    metadata = jsonb_set(
                        COALESCE(metadata, '{}'::jsonb) - 'provider_batch_submission',
                        '{provider_batch}',
                        CAST(:provider_metadata AS jsonb) || jsonb_build_object(
                            'submission', metadata->'provider_batch_submission'
                        ),
                        true
                    )
                WHERE id = :job_id
                  AND status = 'processing'
                  AND claim_token = :claim_token
                """
            ),
            {**_ownership_params(ownership), "provider_metadata": json.dumps(provider_payload)},
        )
        await session.commit()
        return _owned_mutation_applied(result, ownership, "provider_handoff")


async def checkpoint_provider_batch_submission_intent(
    ownership: BatchJobOwnership,
    *,
    provider: str,
    model: str,
    item_count: int,
    request_digest: str,
    execution_charge_plan: dict[str, Any],
    dispatch_attempt: dict[str, str],
) -> bool:
    """Persist provider identity, exact charge plan and admitted attempt before the external call."""

    if not provider or provider != provider.strip():
        raise ValueError("Provider batch submission provider is required")
    if not model or model != model.strip():
        raise ValueError("Provider batch submission model is required")
    if type(item_count) is not int or item_count <= 0:
        raise ValueError("Provider batch submission item_count must be positive")
    if len(request_digest) != 64 or any(character not in "0123456789abcdef" for character in request_digest):
        raise ValueError("Provider batch submission request_digest must be a lowercase SHA-256 digest")
    if not isinstance(execution_charge_plan, dict):
        raise TypeError("Provider batch execution_charge_plan must be an object")
    if (
        not isinstance(dispatch_attempt, dict)
        or set(dispatch_attempt) != {"attempt_id", "usage_event_key"}
        or any(type(value) is not str or not value for value in dispatch_attempt.values())
    ):
        raise ValueError("Provider batch dispatch_attempt must name its attempt_id and usage_event_key")
    payload = json.dumps(
        {
            "schema_version": 2,
            "provider": provider,
            "model": model,
            "correlation_id": ownership.job_id,
            "item_count": item_count,
            "request_digest": request_digest,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "agentflow_execution_charge_plan": execution_charge_plan,
            "agentflow_dispatch_attempt": dispatch_attempt,
        },
        separators=(",", ":"),
    )
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET metadata = jsonb_set(
                        COALESCE(metadata, '{}'::jsonb),
                        '{provider_batch_submission}',
                        CAST(:submission_payload AS jsonb),
                        true
                    )
                WHERE id = :job_id
                  AND status = 'processing'
                  AND claim_token = :claim_token
                """
            ),
            {**_ownership_params(ownership), "submission_payload": payload},
        )
        await session.commit()
        return _owned_mutation_applied(result, ownership, "provider_submission_checkpoint")


def _provider_metadata_payload(provider_metadata: dict[str, Any]) -> str:
    payload = dict(provider_metadata)
    payload["last_polled_at"] = datetime.now(timezone.utc).isoformat()
    return json.dumps(payload)


async def refresh_provider_poll_lease(ownership: ProviderPollOwnership) -> ProviderPollOwnership | None:
    """Renew only a live provider-poll attempt identified by ``ownership``."""
    db = await get_database()
    request_started = time.monotonic()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET provider_poll_heartbeat_at = statement_timestamp(),
                    provider_poll_lease_expires_at = statement_timestamp()
                        + CAST(:lease_seconds AS integer) * INTERVAL '1 second'
                WHERE id = :job_id
                  AND status = 'submitted'
                  AND provider_poll_token = :provider_poll_token
                  AND provider_poll_lease_expires_at > clock_timestamp()
                RETURNING provider_poll_lease_expires_at, provider_poll_heartbeat_at
                """
            ),
            {
                **_provider_poll_ownership_params(ownership),
                "lease_seconds": PROVIDER_POLL_LEASE_SECONDS,
            },
        )
        row = result.first()
        await session.commit()
        if row is None:
            return None
        expires_at, renewed_at = row
        return replace(
            ownership,
            lease_expires_at=expires_at,
            monotonic_deadline=request_started + (expires_at - renewed_at).total_seconds(),
        )


async def verify_provider_poll_ownership(ownership: ProviderPollOwnership) -> bool:
    """Check that a provider-poll claim is still live before an idempotent external write."""
    db = await get_database()
    async with db.async_session_factory() as session:
        return bool(
            await session.scalar(
                sa.text(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM batch_jobs
                        WHERE id = :job_id
                          AND status = 'submitted'
                          AND provider_poll_token = :provider_poll_token
                          AND provider_poll_lease_expires_at > clock_timestamp()
                    )
                    """
                ),
                _provider_poll_ownership_params(ownership),
            )
        )


async def release_provider_poll_lease(
    ownership: ProviderPollOwnership,
    provider_metadata: dict[str, Any] | None = None,
) -> bool:
    """Release a live provider-poll claim and optionally merge its latest metadata."""
    db = await get_database()
    metadata_payload = _provider_metadata_payload(provider_metadata or {})
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET metadata = jsonb_set(
                        COALESCE(metadata, '{}'::jsonb),
                        '{provider_batch}',
                        COALESCE(metadata->'provider_batch', '{}'::jsonb) || CAST(:provider_metadata AS jsonb),
                        true
                    ),
                    provider_poll_token = NULL,
                    provider_poll_started_at = NULL,
                    provider_poll_owner_id = NULL,
                    provider_poll_lease_expires_at = NULL,
                    provider_poll_heartbeat_at = NULL
                WHERE id = :job_id
                  AND status = 'submitted'
                  AND provider_poll_token = :provider_poll_token
                  AND provider_poll_lease_expires_at > clock_timestamp()
                """
            ),
            {**_provider_poll_ownership_params(ownership), "provider_metadata": metadata_payload},
        )
        await session.commit()
        return _provider_poll_mutation_applied(result, ownership, "release")


async def _lock_provider_poll_ownership(session: Any, ownership: ProviderPollOwnership) -> None:
    owned = await session.execute(
        sa.text(
            """
            SELECT id
            FROM batch_jobs
            WHERE id = :job_id
              AND status = 'submitted'
              AND provider_poll_token = :provider_poll_token
              AND provider_poll_lease_expires_at > clock_timestamp()
            FOR UPDATE
            """
        ),
        _provider_poll_ownership_params(ownership),
    )
    if owned.first() is None:
        raise BatchJobClaimLost(
            f"Provider poll claim generation {ownership.generation} was lost for batch job {ownership.job_id!r}"
        )


async def complete_provider_batch_poll(
    ownership: ProviderPollOwnership,
    provider_metadata: dict[str, Any],
    results: list[dict[str, Any]],
) -> bool:
    """Atomically publish terminal provider results and complete the owned job."""
    db = await get_database()
    async with db.async_session_factory() as session:
        try:
            await _lock_provider_poll_ownership(session, ownership)
            if results:
                await _write_results_in_session(session, ownership.job_id, results)
            result = await session.execute(
                sa.text(
                    """
                    UPDATE batch_jobs
                    SET status = 'completed',
                        completed_at = :now,
                        metadata = jsonb_set(
                            COALESCE(metadata, '{}'::jsonb),
                            '{provider_batch}',
                            COALESCE(metadata->'provider_batch', '{}'::jsonb) || CAST(:provider_metadata AS jsonb),
                            true
                        ),
                        provider_poll_token = NULL,
                        provider_poll_started_at = NULL,
                        provider_poll_owner_id = NULL,
                        provider_poll_lease_expires_at = NULL,
                        provider_poll_heartbeat_at = NULL
                    WHERE id = :job_id
                      AND status = 'submitted'
                      AND provider_poll_token = :provider_poll_token
                    """
                ),
                {
                    **_provider_poll_ownership_params(ownership),
                    "now": datetime.now(timezone.utc),
                    "provider_metadata": _provider_metadata_payload(provider_metadata),
                },
            )
            await session.commit()
            return _provider_poll_mutation_applied(result, ownership, "complete")
        except Exception:
            await session.rollback()
            raise


async def fail_provider_batch_poll(
    ownership: ProviderPollOwnership,
    error: str,
    provider_metadata: dict[str, Any] | None = None,
    results: list[dict[str, Any]] | None = None,
) -> bool:
    """Atomically publish any provider results and fail the owned job."""
    db = await get_database()
    async with db.async_session_factory() as session:
        try:
            await _lock_provider_poll_ownership(session, ownership)
            if results:
                await _write_results_in_session(session, ownership.job_id, results)
            result = await session.execute(
                sa.text(
                    """
                    UPDATE batch_jobs
                    SET status = 'failed',
                        error = :error,
                        completed_at = :now,
                        metadata = jsonb_set(
                            COALESCE(metadata, '{}'::jsonb),
                            '{provider_batch}',
                            COALESCE(metadata->'provider_batch', '{}'::jsonb) || CAST(:provider_metadata AS jsonb),
                            true
                        ),
                        provider_poll_token = NULL,
                        provider_poll_started_at = NULL,
                        provider_poll_owner_id = NULL,
                        provider_poll_lease_expires_at = NULL,
                        provider_poll_heartbeat_at = NULL
                    WHERE id = :job_id
                      AND status = 'submitted'
                      AND provider_poll_token = :provider_poll_token
                    """
                ),
                {
                    **_provider_poll_ownership_params(ownership),
                    "error": error,
                    "now": datetime.now(timezone.utc),
                    "provider_metadata": _provider_metadata_payload(provider_metadata or {}),
                },
            )
            await session.commit()
            return _provider_poll_mutation_applied(result, ownership, "fail")
        except Exception:
            await session.rollback()
            raise


async def cancel_provider_batch_poll(
    ownership: ProviderPollOwnership,
    error: str,
    provider_metadata: dict[str, Any],
) -> bool:
    """Atomically cancel the owned provider job and all unfinished items."""
    db = await get_database()
    now = datetime.now(timezone.utc)
    async with db.async_session_factory() as session:
        try:
            await _lock_provider_poll_ownership(session, ownership)
            await session.execute(
                sa.text(
                    """
                    UPDATE batch_job_items
                    SET status = 'cancelled',
                        error = :error,
                        processed_at = :now
                    WHERE job_id = :job_id
                      AND status IN ('pending', 'processing')
                    """
                ),
                {"job_id": ownership.job_id, "error": error, "now": now},
            )
            result = await session.execute(
                sa.text(
                    """
                    UPDATE batch_jobs
                    SET status = 'cancelled',
                        error = :error,
                        completed_at = :now,
                        processed_items = (
                            SELECT COUNT(*) FROM batch_job_items
                            WHERE job_id = :job_id AND status <> 'pending'
                        ),
                        abandonment_reason = 'cancelled',
                        metadata = jsonb_set(
                            COALESCE(metadata, '{}'::jsonb),
                            '{provider_batch}',
                            COALESCE(metadata->'provider_batch', '{}'::jsonb) || CAST(:provider_metadata AS jsonb),
                            true
                        ),
                        provider_poll_token = NULL,
                        provider_poll_started_at = NULL,
                        provider_poll_owner_id = NULL,
                        provider_poll_lease_expires_at = NULL,
                        provider_poll_heartbeat_at = NULL
                    WHERE id = :job_id
                      AND status = 'submitted'
                      AND provider_poll_token = :provider_poll_token
                    """
                ),
                {
                    **_provider_poll_ownership_params(ownership),
                    "error": error,
                    "now": now,
                    "provider_metadata": _provider_metadata_payload(provider_metadata),
                },
            )
            await session.commit()
            return _provider_poll_mutation_applied(result, ownership, "cancel")
        except Exception:
            await session.rollback()
            raise


async def mark_cancelled_in_session(session: Any, job_id: str, reason: str | None = None) -> bool:
    """Cancel a job and its unfinished items inside the caller's transaction.

    A cancelled background sub-agent's subtree Stop commits with it; the batch worker dispatches it.
    """
    cancelled, _subtree_stop = await _mark_cancelled_with_cascade_in_session(session, job_id, reason)
    return cancelled


async def _mark_cancelled_with_cascade_in_session(
    session: Any, job_id: str, reason: str | None
) -> tuple[bool, tuple[str, dict[str, Any], str, str] | None]:
    from framework.knowledge.source_jobs import fail_source_job_in_session

    now = datetime.now(timezone.utc)
    cancel_reason = reason or "Operation cancelled by user request"
    status_result = await session.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET status = 'cancelled',
                error = :error,
                completed_at = :now,
                claim_token = NULL,
                claim_owner_id = NULL,
                claim_started_at = NULL,
                lease_expires_at = NULL,
                heartbeat_at = NULL,
                provider_poll_token = NULL,
                provider_poll_started_at = NULL,
                provider_poll_owner_id = NULL,
                provider_poll_lease_expires_at = NULL,
                provider_poll_heartbeat_at = NULL,
                abandonment_reason = 'cancelled'
            WHERE id = :job_id
              AND status IN ('queued', 'processing', 'submitted')
              AND COALESCE(metadata->>'operation', '') NOT IN ('kb_purge', 'kb_object_purge', 'kb_legacy_extraction')
            RETURNING metadata, created_by_user_id
            """
        ),
        {"job_id": job_id, "error": cancel_reason, "now": now},
    )
    cancelled = status_result.first()
    if cancelled is None:
        return False, None

    from framework.execution.completion_callback import enqueue_batch_completion

    await enqueue_batch_completion(session, job_id, cancelled.metadata, "cancelled")

    await fail_source_job_in_session(session, job_id=job_id, error_message=cancel_reason)

    await session.execute(
        sa.text(
            """
            UPDATE batch_job_items
            SET status = 'cancelled',
                error = :error,
                processed_at = :now
            WHERE job_id = :job_id
              AND status IN ('pending', 'processing')
            """
        ),
        {"job_id": job_id, "error": cancel_reason, "now": now},
    )

    processed_result = await session.execute(
        sa.text(
            """
            SELECT COUNT(*) AS processed_count
            FROM batch_job_items
            WHERE job_id = :job_id
              AND status <> 'pending'
            """
        ),
        {"job_id": job_id},
    )
    processed_count = int(processed_result.scalar() or 0)

    await session.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET processed_items = :processed
            WHERE id = :job_id
            """
        ),
        {"job_id": job_id, "processed": processed_count},
    )
    subtree_stop = await _cancel_background_source_in_session(
        session, job_id=job_id, metadata=cancelled.metadata, user_id=cancelled.created_by_user_id
    )
    return True, subtree_stop


async def mark_cancelled(job_id: str, reason: str | None = None) -> bool:
    """Mark job cancelled and cancel any pending items; a cancelled sub-agent's descendants stop with it."""
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        cancelled, subtree_stop = await _mark_cancelled_with_cascade_in_session(session, job_id, reason)
    if subtree_stop is not None:
        subtree_job_id, request_payload, tenant_id, user_id = subtree_stop
        schedule_subtree_cancellation(subtree_job_id, request_payload, tenant_id=tenant_id, user_id=user_id)
    return cancelled


async def cancel_processing_sub_agent(job_id: str, user_id: str) -> tuple[str, bool]:
    """Durably cancel an owned sub-agent job before its runtime signal is sent."""
    from framework.database.connection import resolved_tenant_name

    db = await get_database()
    subtree_stop = None
    async with db.async_session_factory() as session, session.begin():
        row = (
            (
                await session.execute(
                    sa.text(
                        """
                        SELECT id, status, metadata, created_by_user_id
                        FROM batch_jobs WHERE id=:job_id FOR UPDATE
                        """
                    ),
                    {"job_id": job_id},
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise LookupError(f"Background task '{job_id}' not found")

        job = dict(row)
        metadata = validate_async_job_access(
            job,
            user_id,
            required_operation="sub_agent_async",
            required_config_fields=("conversation_id", "tool_call_id", "tool_name"),
        )
        status = str(row["status"] or "")
        if status in {"cancelled", "completed", "failed"}:
            return status, False
        if status not in {"queued", "processing"}:
            raise ValueError(f"Background task cannot be cancelled from state '{status}'")

        config = metadata["config"]
        conversation_id = config["conversation_id"]
        call_id = config["tool_call_id"]
        if metadata.get("tenant_id") != resolved_tenant_name() or job_id != sub_agent_async_job_id(
            conversation_id, call_id
        ):
            raise ValueError("Background task does not match its tenant-scoped sub-agent request")

        conversation = await session.scalar(
            sa.text("SELECT id FROM conversations WHERE id=:id FOR UPDATE"), {"id": conversation_id}
        )
        request = (
            (
                await session.execute(
                    sa.text(
                        """
                        SELECT conversation_id, call_id, parent_call_id, root_call_id, tool_name, part_type
                        FROM conversation_parts WHERE id=:id FOR UPDATE
                        """
                    ),
                    {"id": build_execution_part_id(conversation_id, call_id)},
                )
            )
            .mappings()
            .one_or_none()
        )
        if conversation is None or request is None:
            raise ValueError("Background task has no persisted sub-agent request")
        if (
            request["conversation_id"] != conversation_id
            or request["call_id"] != call_id
            or request["root_call_id"] != (call_id if config.get("root_call_id") is None else config["root_call_id"])
            or request["parent_call_id"] != config.get("parent_call_id")
            or request["tool_name"] != config["tool_name"]
            or request["part_type"] != "sub_agent_request"
        ):
            raise ValueError("Background task does not match its persisted sub-agent request")

        cancelled, subtree_stop = await _mark_cancelled_with_cascade_in_session(
            session, job_id, "Operation cancelled by user request"
        )
        if not cancelled:
            raise ValueError("Background task changed state while it was being cancelled")

    if subtree_stop is not None:
        subtree_job_id, request_payload, tenant_id, subtree_user_id = subtree_stop
        schedule_subtree_cancellation(subtree_job_id, request_payload, tenant_id=tenant_id, user_id=subtree_user_id)
    return "cancelled", status == "processing"


async def _cancel_background_source_in_session(
    session: Any, *, job_id: str, metadata: dict[str, Any], user_id: str | None
) -> tuple[str, dict[str, Any], str, str] | None:
    """Settle a cancelled background job's request row and queue its descendants' Stop.

    No worker may remain to finalize a job cancelled here, so this transaction
    commits its terminal row, its subtree Stop and a surviving manager's notice.
    """
    operation = metadata.get("operation")
    if operation not in _BACKGROUND_COMPLETION_ROLES_BY_OPERATION:
        return None
    config = metadata["config"]
    conversation_id = config.get("conversation_id")
    if conversation_id is None:
        return None
    result = {"cancelled": True, "status": "cancelled", "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED}
    from framework.services.response_write_fences import cancelled_job_settlement_in_session

    async with cancelled_job_settlement_in_session(
        session, job_id=job_id, owner_id=user_id, metadata=metadata
    ) as completed_at:
        if completed_at is None:
            logger.warning(
                "Cancelled background job has no retained transcript target",
                event="batch.cancelled_source_target_missing",
                data={"job_id": job_id, "conversation_id": conversation_id, "call_id": config["tool_call_id"]},
            )
        else:
            await ExecutionService.complete_execution_part(
                part_id=build_execution_part_id(conversation_id, config["tool_call_id"]),
                output_data=background_result_output_data(result),
                status="cancelled",
                extra_metadata=background_result_extra_metadata(result),
                session=session,
                completed_at=completed_at,
            )
    if operation != "sub_agent_async":
        return None
    owner = require_non_empty_str(user_id, "background job owner")
    tenant_id = require_non_empty_str(metadata.get("tenant_id"), "tenant_id")
    if completed_at is not None:
        await enqueue_cancelled_child_notice_in_session(session, job_id=job_id, user_id=owner)
    parent_call_id = config["tool_call_id"]
    if config.get("delegation_task_id") is not None:
        parent_call_id = await session.scalar(
            sa.text("""SELECT metadata->'config'->>'tool_call_id' FROM batch_jobs
                WHERE id=:task_id AND created_by_user_id=:user_id AND metadata->>'tenant_id'=:tenant_id
                  AND metadata->'config'->>'conversation_id'=:conversation_id"""),
            {
                "task_id": config["delegation_task_id"],
                "user_id": owner,
                "tenant_id": tenant_id,
                "conversation_id": conversation_id,
            },
        )
        if parent_call_id is None:
            raise ValueError("Cancelled delegated conversation address is missing")
    subtree_job_id, request_payload = await enqueue_subtree_cancellation_job_in_session(
        session,
        tenant_id=tenant_id,
        user_id=owner,
        conversation_id=conversation_id,
        parent_call_id=parent_call_id,
    )
    return subtree_job_id, request_payload, tenant_id, owner


async def _write_results_in_session(
    session: Any, job_id: str, results: list[dict[str, Any]], *, recount_progress: bool = True
) -> None:
    """
    Persist per-item results and update processed count.

    Each result dict should include keys:
        - index: int
        - success: bool
        - result: Any
        - error: str | None
    """

    now = datetime.now(timezone.utc)
    completed_params: list[dict[str, Any]] = []
    cancelled_params: list[dict[str, Any]] = []
    failed_params: list[dict[str, Any]] = []
    for record in results:
        record_status = record.get("status")
        if record_status is not None and record_status != "cancelled":
            raise ValueError(
                f"Unsupported batch result status override: {record_status!r}; "
                "only 'cancelled' may override the success-derived status"
            )
        if record_status == "cancelled":
            result_value = record.get("result")
            cancelled_params.append(
                {
                    "job_id": job_id,
                    "index": record["index"],
                    "result": json.dumps(result_value) if result_value is not None else None,
                    "error": record.get("error"),
                    "now": now,
                }
            )
        elif record["success"]:
            result_value = record.get("result")
            completed_params.append(
                {
                    "job_id": job_id,
                    "index": record["index"],
                    "result": json.dumps(result_value) if result_value is not None else None,
                    "now": now,
                }
            )
        else:
            failed_params.append(
                {
                    "job_id": job_id,
                    "index": record["index"],
                    "error": record.get("error"),
                    "now": now,
                }
            )

    if completed_params:
        completed_update = sa.text(
            """
            UPDATE batch_job_items
            SET status = 'completed',
                result = CAST(:result AS jsonb),
                processed_at = :now
            WHERE job_id = :job_id
              AND item_index = :index
              AND status IN ('pending', 'processing')
            """
        )
        for param_chunk in _chunked(completed_params, JOB_ITEM_WRITE_CHUNK_SIZE):
            await session.execute(completed_update, param_chunk)
    if cancelled_params:
        cancelled_update = sa.text(
            """
            UPDATE batch_job_items
            SET status = 'cancelled',
                result = CAST(:result AS jsonb),
                error = :error,
                processed_at = :now
            WHERE job_id = :job_id
              AND item_index = :index
              AND status IN ('pending', 'processing')
            """
        )
        for param_chunk in _chunked(cancelled_params, JOB_ITEM_WRITE_CHUNK_SIZE):
            await session.execute(cancelled_update, param_chunk)
    if failed_params:
        failed_update = sa.text(
            """
            UPDATE batch_job_items
            SET status = 'failed',
                error = :error,
                processed_at = :now
            WHERE job_id = :job_id
              AND item_index = :index
              AND status IN ('pending', 'processing')
            """
        )
        for param_chunk in _chunked(failed_params, JOB_ITEM_WRITE_CHUNK_SIZE):
            await session.execute(failed_update, param_chunk)

    if recount_progress:
        await _recount_progress_in_session(session, job_id)


async def _recount_progress_in_session(session: Any, job_id: str) -> None:
    await session.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET processed_items = (
                SELECT COUNT(*)
                FROM batch_job_items
                WHERE job_id = :job_id
                  AND status <> 'pending'
            )
            WHERE id = :job_id
            """
        ),
        {"job_id": job_id},
    )


async def lock_processing_claim_in_session(session: Any, ownership: BatchJobOwnership) -> None:
    """Fence caller-owned mutations and serialize them with cancellation or claim takeover."""
    owned = await session.execute(
        sa.text(
            "SELECT id FROM batch_jobs WHERE id = :job_id AND status = 'processing' "
            "AND claim_token = :claim_token AND claim_generation = :claim_generation "
            "AND claim_owner_id = :claim_owner_id AND lease_expires_at > clock_timestamp() FOR UPDATE"
        ),
        {
            **_ownership_params(ownership),
            "claim_generation": ownership.generation,
            "claim_owner_id": ownership.owner_id,
        },
    )
    if owned.first() is None:
        raise BatchJobClaimLost(
            f"Batch job {ownership.job_id!r} no longer belongs to claim generation {ownership.generation}"
        )


async def save_results_in_session(
    session: Any, ownership: BatchJobOwnership, results: list[dict[str, Any]], *, recount_progress: bool = True
) -> None:
    """Persist results in the caller's transaction only while the local processing claim is current."""
    await lock_processing_claim_in_session(session, ownership)
    await _write_results_in_session(session, ownership.job_id, results, recount_progress=recount_progress)


async def save_results(
    ownership: BatchJobOwnership, results: list[dict[str, Any]], *, recount_progress: bool = True
) -> None:
    """Persist results only while the local processing claim is current."""
    db = await get_database()
    async with db.async_session_factory() as session:
        try:
            await save_results_in_session(session, ownership, results, recount_progress=recount_progress)
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def refresh_progress(ownership: BatchJobOwnership) -> None:
    """Refresh a page's coarse counter without delaying per-item result durability."""
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await lock_processing_claim_in_session(session, ownership)
        await _recount_progress_in_session(session, ownership.job_id)


async def get_status(job_id: str) -> dict[str, Any] | None:
    """Fetch job status row."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT id, created_by_user_id, status,
                       total_items, processed_items, created_at,
                       started_at, claim_started_at, heartbeat_at,
                       lease_expires_at, completed_at, error, metadata
                FROM batch_jobs
                WHERE id = :job_id
                """
            ),
            {"job_id": job_id},
        )
        row = result.first()
        return dict(row._mapping) if row else None


async def get_results(
    job_id: str,
    offset: int,
    limit: int,
) -> list[dict[str, Any]]:
    """Fetch paginated job item results."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT item_index, item_data, status, result, error, processed_at
                FROM batch_job_items
                WHERE job_id = :job_id
                ORDER BY item_index
                LIMIT :limit OFFSET :offset
                """
            ),
            {"job_id": job_id, "limit": limit, "offset": offset},
        )
        rows = result.fetchall()

    records: list[dict[str, Any]] = []
    for row in rows:
        item_data = _decode_json_column(row.item_data)
        result_data = _decode_json_column(row.result) if row.result is not None else None
        records.append(
            {
                "index": row.item_index,
                "input": item_data,
                "status": row.status,
                "result": result_data,
                "error": row.error,
                "processed_at": row.processed_at.isoformat() if row.processed_at else None,
            }
        )

    return records


async def count_results(job_id: str) -> int:
    """Count all item result rows for a job."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT COUNT(*) AS total_count
                FROM batch_job_items
                WHERE job_id = :job_id
                """
            ),
            {"job_id": job_id},
        )
        return int(result.scalar() or 0)


async def count_item_statuses(job_id: str) -> dict[str, int]:
    """Count job items by status for checkpoint-aware finalization."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT status, COUNT(*) AS status_count
                FROM batch_job_items
                WHERE job_id = :job_id
                GROUP BY status
                """
            ),
            {"job_id": job_id},
        )
        return {str(row.status): int(row.status_count or 0) for row in result.fetchall()}


async def count_kb_ingest_outcomes(job_id: str) -> dict[str, int]:
    """Read durable extraction outcomes without mistaking an empty file for an indexed one."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT COUNT(*) FILTER (WHERE status = 'failed') AS failed_items,
                       COUNT(*) FILTER (
                           WHERE status = 'completed'
                             AND result @> '{"status": "skipped_empty", "chunk_count": 0}'::jsonb
                       ) AS empty_items,
                       COUNT(*) FILTER (
                           WHERE status = 'completed'
                             AND result->>'status' IN ('added', 'updated', 'skipped')
                             AND CASE WHEN jsonb_typeof(result->'chunk_count') = 'number'
                                      THEN (result->>'chunk_count')::numeric >= 1
                                       AND mod((result->>'chunk_count')::numeric, 1) = 0
                                      ELSE FALSE END
                       ) AS indexed_items
                FROM batch_job_items
                WHERE job_id = :job_id
                """
            ),
            {"job_id": job_id},
        )
        return dict(result.mappings().one())


async def count_kb_reindex_outcomes(job_id: str) -> dict[str, int]:
    """Read the per-file outcomes of a reindex (or file-creation) job's retained source snapshot."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT COUNT(*) FILTER (WHERE s.state = 'failed') AS failed_items,
                       COUNT(*) FILTER (WHERE s.state = 'empty') AS empty_items,
                       COUNT(*) FILTER (WHERE s.state = 'indexed') AS indexed_items
                FROM batch_jobs j
                CROSS JOIN LATERAL jsonb_array_elements(j.metadata->'config'->'source_versions') AS version
                JOIN kb_source_files s
                  ON s.kb_id = CAST(j.metadata->'config'->>'kb_id' AS uuid)
                 AND s.document_id = version->>'document_id'
                 AND s.generation = CAST(version->>'generation' AS uuid)
                WHERE j.id = :job_id
                """
            ),
            {"job_id": job_id},
        )
        return dict(result.mappings().one())


async def get_job(job_id: str) -> dict[str, Any] | None:
    """
    Get a job by ID with its request payload.

    Args:
        job_id: The job ID to fetch

    Returns:
        Job dict with request_payload, or None if not found
    """
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT id, created_by_user_id, status,
                       total_items, processed_items, created_at,
                       started_at, claim_started_at, heartbeat_at,
                       lease_expires_at, completed_at, error, metadata
                FROM batch_jobs
                WHERE id = :job_id
                """
            ),
            {"job_id": job_id},
        )
        row = result.first()
        if not row:
            return None

        job = dict(row._mapping)

        return await _attach_request_payload(session, job)


# Kept in sync with the queue expression index introduced by 0400.
_INTERACTIVE_QUEUE_ORDER = (
    "CASE WHEN metadata->>'operation' IN ('artifact_action_follow_up', 'background_completion_follow_up', "
    "'child_message_wake', 'goal_check_now', 'question_answer_follow_up', 'slack_turn', 'teams_turn') "
    "THEN 0 ELSE 1 END"
)


async def get_pending_jobs(
    tenant_id: str | None = None,
    limit: int = 10,
    include_request_payload: bool = True,
    *,
    prefer_interactive: bool = False,
) -> list[dict[str, Any]]:
    """
    Get pending (queued) jobs, optionally filtered by tenant.

    Args:
        tenant_id: Optional tenant scope for queued jobs
        limit: Maximum number of jobs to return
        include_request_payload: Include the serialized item payloads with
            each job. Workers set this false so polling stays cheap for very
            large queued jobs; processors fetch only pending rows after they
            claim a job.

    Returns:
        List of pending job dicts
    """
    clauses = ["status = 'queued'", "(run_after IS NULL OR run_after <= statement_timestamp())"]
    params: dict[str, Any] = {"limit": limit}
    if tenant_id is not None:
        clauses.append("metadata->>'tenant_id' = CAST(:tenant_id AS text)")
        params["tenant_id"] = tenant_id
    where_clause = " AND ".join(clauses)
    ordering = f"{_INTERACTIVE_QUEUE_ORDER}, created_at, id" if prefer_interactive else "created_at, id"

    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                f"""
                SELECT id, created_by_user_id, status, claim_generation,
                       total_items, processed_items, created_at,
                       run_after, started_at, claim_started_at, heartbeat_at,
                       lease_expires_at, completed_at, error, metadata
                FROM batch_jobs
                WHERE {where_clause}
                ORDER BY {ordering}
                LIMIT :limit
                """  # noqa: S608  # QRY-5: `where_clause` joins literal predicates (tenant binds as :tenant_id); `ordering` is `_INTERACTIVE_QUEUE_ORDER` or a literal
            ),
            params,
        )

        rows = result.fetchall()
        jobs = []
        for row in rows:
            job = dict(row._mapping)
            if include_request_payload:
                job = await _attach_request_payload(session, job)
            else:
                job["metadata"] = parse_metadata_dict(job.get("metadata")) or {}
            jobs.append(job)

        return jobs


async def get_batch_queue_depth(tenant_id: str | None = None) -> dict[str, Any]:
    """Return queued batch-job depth for one tenant or the current tenant database."""
    clauses = ["status = 'queued'"]
    params: dict[str, Any] = {}
    if tenant_id is not None:
        clauses.append("metadata->>'tenant_id' = CAST(:tenant_id AS text)")
        params["tenant_id"] = tenant_id
    where_clause = " AND ".join(clauses)

    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                f"""
                SELECT COUNT(*) AS pending,
                       MIN(created_at) AS oldest_pending_at
                FROM batch_jobs
                WHERE {where_clause}
                """  # noqa: S608  # QRY-5: `where_clause` joins literal predicates; the tenant binds as :tenant_id
            ),
            params,
        )
        row = result.mappings().one()
        return {
            "pending": int(row["pending"] or 0),
            "oldest_pending_at": row["oldest_pending_at"],
        }


async def claim_submitted_provider_jobs(
    tenant_id: str | None = None,
    limit: int = 10,
) -> list[SubmittedProviderJobClaim]:
    """Atomically distribute available submitted provider jobs across polling workers."""
    if limit <= 0:
        raise ValueError("Provider poll claim limit must be positive")
    clauses = ["status = 'submitted'", "metadata ? 'provider_batch'"]
    params: dict[str, Any] = {
        "limit": limit,
        "provider_poll_owner_id": PROVIDER_POLL_OWNER_ID,
        "lease_seconds": PROVIDER_POLL_LEASE_SECONDS,
    }
    if tenant_id is not None:
        clauses.append("metadata->>'tenant_id' = CAST(:tenant_id AS text)")
        params["tenant_id"] = tenant_id
    clauses.append("(provider_poll_token IS NULL OR provider_poll_lease_expires_at <= statement_timestamp())")
    where_clause = " AND ".join(clauses)

    request_started = time.monotonic()
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                f"""
                WITH candidates AS (
                    SELECT id
                    FROM batch_jobs
                    WHERE {where_clause}
                    ORDER BY COALESCE(
                        (metadata->'provider_batch'->>'last_polled_at')::timestamptz,
                        started_at,
                        created_at
                    ), id
                    FOR UPDATE SKIP LOCKED
                    LIMIT :limit
                )
                UPDATE batch_jobs AS job
                SET provider_poll_token = gen_random_uuid(),
                    provider_poll_generation = provider_poll_generation + 1,
                    provider_poll_started_at = statement_timestamp(),
                    provider_poll_owner_id = :provider_poll_owner_id,
                    provider_poll_lease_expires_at = statement_timestamp()
                        + CAST(:lease_seconds AS integer) * INTERVAL '1 second',
                    provider_poll_heartbeat_at = statement_timestamp()
                FROM candidates
                WHERE job.id = candidates.id
                RETURNING job.id, job.created_by_user_id, job.status,
                          job.total_items, job.processed_items, job.created_at,
                          job.started_at, job.claim_started_at, job.heartbeat_at,
                          job.lease_expires_at, job.completed_at, job.error, job.metadata,
                          job.provider_poll_token, job.provider_poll_generation,
                          job.provider_poll_owner_id, job.provider_poll_lease_expires_at
                """  # noqa: S608  # QRY-5: `where_clause` joins literal predicates; filters bind as params
            ),
            params,
        )
        rows = result.mappings().all()
        await session.commit()

    claims: list[SubmittedProviderJobClaim] = []
    for row in rows:
        job = dict(row)
        job["metadata"] = parse_metadata_dict(job.get("metadata")) or {}
        claims.append(
            SubmittedProviderJobClaim(
                job=job,
                ownership=_provider_poll_ownership_from_mapping(row, request_started),
            )
        )
    return claims


async def list_jobs(
    *,
    user_id: str | None,
    tenant_id: str | None,
    status: str | None = None,
    operation: str | None = None,
    conversation_id: str | None = None,
    offset: int = 0,
    limit: int = 100,
) -> tuple[list[dict[str, Any]], int]:
    """List jobs owned by a user with optional filters."""
    clauses = ["created_by_user_id IS NOT DISTINCT FROM :user_id"]
    params: dict[str, Any] = {"user_id": user_id, "offset": offset, "limit": limit}
    if tenant_id is not None:
        clauses.append("metadata->>'tenant_id' = :tenant_id")
        params["tenant_id"] = tenant_id
    if status:
        clauses.append("status = :status")
        params["status"] = status
    if operation:
        clauses.append("metadata->>'operation' = :operation")
        params["operation"] = operation
    if conversation_id is not None:
        clauses.append("metadata->'config'->>'conversation_id' = :conversation_id")
        params["conversation_id"] = conversation_id
    where_clause = " AND ".join(clauses)

    db = await get_database()
    async with db.async_session_factory() as session:
        total_result = await session.execute(
            sa.text(f"SELECT COUNT(*) FROM batch_jobs WHERE {where_clause}"),  # noqa: S608  # QRY-5: `where_clause` joins literal status/tenant predicates; values bind as params
            params,
        )
        total = int(total_result.scalar() or 0)
        result = await session.execute(
            sa.text(
                f"""
                SELECT id, created_by_user_id, status,
                       total_items, processed_items, created_at,
                       started_at, claim_started_at, heartbeat_at,
                       lease_expires_at, completed_at, error, metadata
                FROM batch_jobs
                WHERE {where_clause}
                ORDER BY created_at DESC
                LIMIT :limit OFFSET :offset
                """  # noqa: S608  # QRY-5: `where_clause` joins literal status/tenant predicates; values bind as params
            ),
            params,
        )
        return [dict(row._mapping) for row in result.fetchall()], total


async def delete_job(job_id: str) -> bool:
    """Delete only a terminal job with no retained protected writes, under its row lock."""
    db = await get_database()
    async with db.async_session_factory() as session:
        job = (
            (
                await session.execute(
                    sa.text("SELECT status, metadata FROM batch_jobs WHERE id=:job_id FOR UPDATE"),
                    {"job_id": job_id},
                )
            )
            .mappings()
            .one_or_none()
        )
        if job is None:
            return False
        if job["status"] not in ASYNC_JOB_TERMINAL_STATUSES or job["status"] == "submission_unknown":
            raise BatchJobDeletionConflict("Cancel the batch before deleting it")
        metadata = job["metadata"]
        if (
            isinstance(metadata, dict)
            and metadata.get("operation") == "foreground_approval"
            and await session.scalar(
                sa.text("SELECT EXISTS (SELECT 1 FROM foreground_approval_checkpoints WHERE predecessor_job_id=:id)"),
                {"id": job_id},
            )
        ):
            raise BatchJobDeletionConflict("A later foreground approval retains this predecessor's evidence")
        if metadata is not None:
            if not isinstance(metadata, dict):
                raise BatchJobDeletionConflict("Job write retention metadata is invalid; deletion is blocked")
            if "_writer_intents" in metadata:
                pending = metadata["_writer_intents"]
                if not isinstance(pending, dict) or pending:
                    raise BatchJobDeletionConflict("Job has pending or invalid protected writes; deletion is blocked")
        if isinstance(metadata, dict) and metadata.get("operation") == "kb_purge":
            pending_purge = await session.scalar(
                sa.text(
                    "SELECT EXISTS(SELECT 1 FROM knowledge_base_deletions WHERE job_id=:id AND completed_at IS NULL)"
                ),
                {"id": job_id},
            )
            if pending_purge:
                raise BatchJobDeletionConflict("Knowledge base physical purge is pending")
        if isinstance(metadata, dict) and metadata.get("operation") == "kb_object_purge":
            pending = await session.scalar(
                sa.text(
                    "SELECT EXISTS(SELECT 1 FROM knowledge_base_object_deletions "
                    "WHERE job_id=:id AND completed_at IS NULL)"
                ),
                {"id": job_id},
            )
            if pending:
                raise BatchJobDeletionConflict("Knowledge base object cleanup is pending")
        if (
            isinstance(metadata, dict)
            and metadata.get("operation") == "kb_legacy_extraction"
            and (
                job["status"] != "completed"
                or await session.scalar(
                    sa.text("SELECT EXISTS(SELECT 1 FROM knowledge_base_storage_writes WHERE writer_job_id=:id)"),
                    {"id": job_id},
                )
            )
        ):
            raise BatchJobDeletionConflict("Complete legacy extraction or its operator cleanup before deletion")
        result = await session.execute(
            sa.text("DELETE FROM batch_jobs WHERE id=:job_id"),
            {"job_id": job_id},
        )
        await session.commit()
        return (result.rowcount or 0) > 0


async def recover_stale_batch_jobs(
    tenant_id: str | None = None,
    limit: int = STALE_RECOVERY_BATCH_SIZE,
) -> int:
    """Recover non-async batch jobs whose persisted processing lease expired.

    Covers the case where a worker crashes after mark_processing but before
    completing the job. Self-managed request-task jobs are terminally failed
    because the batch worker cannot safely replay them; worker-owned jobs are
    reset to 'queued'. Async jobs and shared short-lease root wakes have their
    own bounded recovery path in recover_stale_async_jobs.
    """
    if limit <= 0:
        raise ValueError("Stale recovery limit must be positive")
    managed_error = "Background job did not report completion before the stale timeout"
    provider_unknown_error = "Provider submission outcome is unknown after the processing lease expired"
    db = await get_database()
    async with db.async_session_factory() as session:
        tenant_clause = "AND metadata->>'tenant_id' = :tenant_id" if tenant_id else ""
        stale_result = await session.execute(
            sa.text(
                f"""
                SELECT id
                FROM batch_jobs
                WHERE status = 'processing'
                  AND lease_expires_at < statement_timestamp()
                  AND (
                      metadata->>'operation' IS NULL
                      OR metadata->>'operation' NOT IN {_ASYNC_RECOVERY_OPERATIONS_SQL}
                  )
                  {tenant_clause}
                ORDER BY lease_expires_at, id
                LIMIT :limit
                FOR UPDATE SKIP LOCKED
                """  # noqa: S608  # QRY-5: `_ASYNC_RECOVERY_OPERATIONS_SQL` is built from a fixed operation set; `tenant_clause` is a literal, tenant binds
            ),
            {
                "limit": limit,
                **({"tenant_id": tenant_id} if tenant_id else {}),
            },
        )
        stale_job_ids = [str(row.id) for row in stale_result.fetchall()]
        if not stale_job_ids:
            await session.commit()
            return 0
        provider_result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                    SET status = 'submission_unknown',
                        error = :provider_unknown_error,
                        completed_at = NULL,
                        claim_token = NULL,
                        claim_started_at = NULL,
                        lease_expires_at = NULL,
                        heartbeat_at = NULL,
                        abandonment_reason = 'provider_submission_outcome_unknown'
                    WHERE status = 'processing'
                      AND id = ANY(CAST(:job_ids AS VARCHAR(255)[]))
                      AND metadata->'config'->>'execution_mode' = 'provider_batch'
                      AND jsonb_typeof(metadata->'provider_batch_submission') = 'object'
                    RETURNING id
                """
            ),
            {
                "job_ids": stale_job_ids,
                "provider_unknown_error": provider_unknown_error,
            },
        )
        ambiguous_provider_jobs = len(provider_result.fetchall())
        managed_result = await session.execute(
            sa.text(
                """
                WITH stale_jobs AS (
                    UPDATE batch_jobs
                    SET status = 'failed',
                        error = :managed_error,
                        processed_items = total_items,
                        completed_at = statement_timestamp(),
                        claim_token = NULL,
                        claim_started_at = NULL,
                        lease_expires_at = NULL,
                        heartbeat_at = NULL,
                        abandonment_reason = 'lease_expired'
                    WHERE status = 'processing'
                      AND id = ANY(CAST(:job_ids AS VARCHAR(255)[]))
                      AND (
                          metadata->'config'->>'managed_by' = :managed_by
                          OR metadata->'config'->>'stale_recovery_policy' = :fail_recovery_policy
                      )
                    RETURNING id
                ), failed_items AS (
                    UPDATE batch_job_items
                    SET status = 'failed',
                        error = :managed_error,
                        processed_at = statement_timestamp()
                    WHERE job_id IN (SELECT id FROM stale_jobs)
                      AND status IN ('pending', 'processing')
                    RETURNING job_id
                )
                SELECT
                    (SELECT COUNT(*) FROM stale_jobs) AS failed_count,
                    (SELECT COUNT(*) FROM failed_items) AS failed_item_count
                """
            ),
            {
                "job_ids": stale_job_ids,
                "managed_error": managed_error,
                "managed_by": SELF_MANAGED_JOB_MARKER,
                "fail_recovery_policy": FAIL_ON_STALE_RECOVERY_POLICY,
            },
        )
        managed_counts = managed_result.mappings().one()
        failed_managed = int(managed_counts["failed_count"] or 0)
        failed_managed_items = int(managed_counts["failed_item_count"] or 0)
        result = await session.execute(
            sa.text(
                """
                UPDATE batch_jobs
                SET status = 'queued',
                    started_at = NULL,
                    claim_token = NULL,
                    claim_started_at = NULL,
                    lease_expires_at = NULL,
                    heartbeat_at = NULL,
                    abandonment_reason = 'lease_expired'
                WHERE status = 'processing'
                  AND id = ANY(CAST(:job_ids AS VARCHAR(255)[]))
                  AND COALESCE(metadata->'config'->>'managed_by', '') <> :managed_by
                  AND COALESCE(metadata->'config'->>'stale_recovery_policy', '') <> :fail_recovery_policy
                  AND NOT (
                      COALESCE(metadata->'config'->>'execution_mode', '') = 'provider_batch'
                      AND COALESCE(jsonb_typeof(metadata->'provider_batch_submission'), '') = 'object'
                  )
                """
            ),
            {
                "job_ids": stale_job_ids,
                "managed_by": SELF_MANAGED_JOB_MARKER,
                "fail_recovery_policy": FAIL_ON_STALE_RECOVERY_POLICY,
            },
        )
        recovered = int(result.rowcount or 0)
        await session.commit()
    if recovered or failed_managed or ambiguous_provider_jobs:
        logger.info(
            f"Recovered {recovered} stale batch job(s) and failed {failed_managed} non-replayable "
            f"background job(s) with {failed_managed_items} item(s) for tenant {tenant_id or 'all'}"
        )
    return recovered + failed_managed + ambiguous_provider_jobs


def _recovered_background_result(status: str, item_rows: list[Any], error: str | None) -> Any:
    if status == "completed":
        results = [_decode_json_column(getattr(item_row, "result", None)) for item_row in item_rows]
        if len(results) == 1:
            return results[0]
        return {"results": results}
    if status == "cancelled":
        result = next(
            (
                _decode_json_column(getattr(item_row, "result", None))
                for item_row in item_rows
                if getattr(item_row, "result", None) is not None
            ),
            None,
        )
        if isinstance(result, dict):
            return result
        return {"cancelled": True, "status": "cancelled", "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED}

    item_error = next(
        (
            str(item_row.error)
            for item_row in item_rows
            if getattr(item_row, "error", None) is not None and str(item_row.error)
        ),
        None,
    )
    message = item_error or error or "Recovered stale async job with terminal item state"
    return {"error_message": message, "error_type": "RecoveredStaleAsyncJob"}


def _classify_stale_async_items(
    *, item_count: int, all_completed: bool | None, any_failed: bool | None, any_cancelled: bool | None
) -> tuple[str | None, str | None]:
    """Classify persisted item state without loading every row into memory."""
    if item_count and all_completed:
        return "completed", None
    if any_failed:
        return "failed", "Recovered stale async job with failed item state"
    if any_cancelled:
        return "cancelled", "Recovered stale async job with cancelled item state"
    return None, None


async def recover_stale_async_jobs(
    tenant_id: str | None = None,
    limit: int = STALE_RECOVERY_BATCH_SIZE,
) -> int:
    """Recover one bounded batch of stale async jobs left processing across restarts."""
    from config.settings import ASYNC_STALE_RECOVERY_MAX_ATTEMPTS

    if limit <= 0:
        raise ValueError("Stale async recovery limit must be positive")
    if tenant_id is not None and tenant_id != get_current_tenant():
        raise ValueError("Stale recovery must target the active tenant database")
    db = await get_database()
    recovered = 0
    changed_conversations: set[tuple[str | None, str]] = set()
    follow_up_outbox_rows: list[tuple[str, dict[str, Any]]] = []
    async with db.async_session_factory() as session:
        try:
            tenant_clause = "AND metadata->>'tenant_id' = :tenant_id" if tenant_id is not None else ""
            invalid_metadata_sql = f"""(
                jsonb_typeof(metadata) IS DISTINCT FROM 'object'
                OR jsonb_typeof(metadata->'operation') IS DISTINCT FROM 'string'
                OR (metadata->>'operation' IN {_ASYNC_RECOVERY_OPERATIONS_SQL} AND (
                    jsonb_typeof(metadata->'config') IS DISTINCT FROM 'object'
                    OR jsonb_typeof(metadata->'tenant_id') IS DISTINCT FROM 'string'))
            )"""
            result = await session.execute(
                sa.text(
                    f"""
                    SELECT id, total_items, metadata, started_at, failed_attempts, statement_timestamp() AS observed_at,
                           {invalid_metadata_sql} AS invalid_metadata
                    FROM batch_jobs
                    WHERE status = 'processing'
                      AND lease_expires_at < statement_timestamp()
                      AND ((metadata->>'operation' IN {_ASYNC_RECOVERY_OPERATIONS_SQL} {tenant_clause})
                           OR {invalid_metadata_sql})
                    ORDER BY started_at ASC, id ASC
                    LIMIT :limit
                    FOR UPDATE SKIP LOCKED
                    """  # noqa: S608  # QRY-5: `invalid_metadata_sql`/`tenant_clause` are literals; `_ASYNC_RECOVERY_OPERATIONS_SQL` is a fixed operation set
                ),
                {
                    "limit": limit,
                    **({"tenant_id": tenant_id} if tenant_id is not None else {}),
                },
            )
            stale_jobs = result.fetchall()
            if not stale_jobs:
                await session.commit()
                return 0

            now = stale_jobs[0].observed_at
            invalid_ids = [str(row.id) for row in stale_jobs if row.invalid_metadata]
            if invalid_ids:
                # The selected rows are locked and expired. Quarantine only the
                # job outcome: item results, provider attempts and charges remain
                # immutable evidence, never guessed or replayed from corrupt data.
                await session.execute(
                    sa.text("""
                        UPDATE batch_jobs SET status='failed', completed_at=:now,
                            error='Invalid batch job metadata', abandonment_reason='invalid_metadata',
                            claim_token=NULL, claim_started_at=NULL, claim_owner_id=NULL,
                            lease_expires_at=NULL, heartbeat_at=NULL, run_after=NULL
                        WHERE id=ANY(CAST(:job_ids AS VARCHAR(255)[]))
                            AND status='processing' AND lease_expires_at<:now
                    """),
                    {"job_ids": invalid_ids, "now": now},
                )
                recovered += len(invalid_ids)
                logger.error(
                    "Quarantined expired jobs with invalid metadata",
                    event="batch_job.invalid_metadata",
                    data={"job_ids": invalid_ids},
                )
            stale_jobs = [row for row in stale_jobs if not row.invalid_metadata]
            if not stale_jobs:
                await session.commit()
                return recovered
            stale_job_ids = [str(row.id) for row in stale_jobs]
            summary_result = await session.execute(
                sa.text(
                    """
                    SELECT job_id,
                           COUNT(*) AS item_count,
                           BOOL_AND(status = 'completed') AS all_completed,
                           BOOL_OR(status = 'failed') AS any_failed,
                           BOOL_OR(status = 'cancelled') AS any_cancelled,
                           MAX(processed_at) AS last_item_processed_at
                    FROM batch_job_items
                    WHERE job_id = ANY(CAST(:job_ids AS VARCHAR(255)[]))
                    GROUP BY job_id
                    """
                ),
                {"job_ids": stale_job_ids},
            )
            item_summaries = {str(summary.job_id): summary for summary in summary_result.fetchall()}
            parsed_jobs: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
            response_job_ids: list[str] = []
            for row in stale_jobs:
                metadata = row.metadata
                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except json.JSONDecodeError as e:
                        logger.warning(
                            f"Skipping stale job with invalid metadata JSON (job_id={row.id}): {e}",
                        )
                        continue
                if not isinstance(metadata, dict):
                    continue

                operation = metadata.get("operation")
                metadata_tenant_id = metadata.get("tenant_id")
                config = metadata.get("config") if isinstance(metadata.get("config"), dict) else {}
                if operation not in _ASYNC_RECOVERY_OPERATIONS:
                    continue
                if tenant_id is not None and metadata_tenant_id != tenant_id:
                    continue

                job_id = str(row.id)
                parsed_jobs[job_id] = (metadata, config)
                tool_call_id = config.get("tool_call_id")
                if isinstance(tool_call_id, str) and tool_call_id.strip():
                    response_job_ids.append(job_id)

            item_rows_by_job_id: dict[str, list[Any]] = {job_id: [] for job_id in response_job_ids}
            if response_job_ids:
                item_result = await session.execute(
                    sa.text(
                        """
                        SELECT job_id, status, result, error, processed_at
                        FROM batch_job_items
                        WHERE job_id = ANY(CAST(:job_ids AS VARCHAR(255)[]))
                        ORDER BY job_id, item_index
                        """
                    ),
                    {"job_ids": response_job_ids},
                )
                for item_row in item_result.fetchall():
                    item_rows_by_job_id[str(item_row.job_id)].append(item_row)

            candidates: list[_StaleAsyncRecoveryCandidate] = []
            for row in stale_jobs:
                job_id = str(row.id)
                parsed_job = parsed_jobs.get(job_id)
                if parsed_job is None:
                    continue
                metadata, config = parsed_job
                summary = item_summaries.get(job_id)
                item_count = int(summary.item_count) if summary is not None else 0
                status, error = _classify_stale_async_items(
                    item_count=item_count,
                    all_completed=summary.all_completed if summary is not None else None,
                    any_failed=summary.any_failed if summary is not None else None,
                    any_cancelled=summary.any_cancelled if summary is not None else None,
                )
                exhausted = status is None and row.failed_attempts + 1 >= ASYNC_STALE_RECOVERY_MAX_ATTEMPTS
                if exhausted:
                    status = "failed"
                    error = STALE_ASYNC_RECOVERY_EXHAUSTED_ERROR
                candidates.append(
                    _StaleAsyncRecoveryCandidate(
                        job_id=job_id,
                        total_items=int(row.total_items or 0),
                        started_at=row.started_at,
                        metadata=metadata,
                        config=config,
                        item_count=item_count,
                        last_item_processed_at=(summary.last_item_processed_at if summary is not None else None),
                        response_item_rows=item_rows_by_job_id.get(job_id, []),
                        status=status,
                        error=error,
                        abandonment_reason="stale_recovery_exhausted" if exhausted else "lease_expired",
                    )
                )

            requeue_candidates = [candidate for candidate in candidates if candidate.status is None]
            terminal_candidates = [candidate for candidate in candidates if candidate.status is not None]

            if requeue_candidates:
                requeue_result = await session.execute(
                    sa.text(
                        """
                        UPDATE batch_jobs AS jobs
                        SET status = 'queued',
                            processed_items = 0,
                            failed_attempts = jobs.failed_attempts + 1,
                            started_at = NULL,
                            completed_at = NULL,
                            error = NULL,
                            claim_token = NULL,
                            claim_started_at = NULL,
                            lease_expires_at = NULL,
                            heartbeat_at = NULL,
                            abandonment_reason = 'lease_expired'
                        FROM unnest(
                            CAST(:job_ids AS VARCHAR(255)[]),
                            CAST(:started_ats AS TIMESTAMPTZ[])
                        ) AS candidates(id, started_at)
                        WHERE jobs.id = candidates.id
                          AND jobs.status = 'processing'
                          AND jobs.started_at = candidates.started_at
                          AND jobs.lease_expires_at < :now
                        RETURNING jobs.id, jobs.status, jobs.started_at, jobs.completed_at, jobs.claim_token,
                                  jobs.claim_started_at, jobs.lease_expires_at, jobs.heartbeat_at,
                                  jobs.abandonment_reason, jobs.metadata
                        """
                    ),
                    {
                        "job_ids": [candidate.job_id for candidate in requeue_candidates],
                        "started_ats": [candidate.started_at for candidate in requeue_candidates],
                        "now": now,
                    },
                )
                requeued_job_rows = requeue_result.mappings().all()
                requeued_job_ids = {str(requeued_row["id"]) for requeued_row in requeued_job_rows}
                skipped_requeue_ids = {candidate.job_id for candidate in requeue_candidates} - requeued_job_ids
                for skipped_job_id in sorted(skipped_requeue_ids):
                    logger.info(f"Skipping stale job {skipped_job_id} — started_at changed (worker still alive?)")

                if requeued_job_ids:
                    await session.execute(
                        sa.text(
                            """
                            UPDATE batch_job_items
                            SET status = 'pending',
                                result = NULL,
                                error = NULL,
                                processed_at = NULL
                            WHERE job_id = ANY(CAST(:job_ids AS VARCHAR(255)[]))
                            """
                        ),
                        {"job_ids": sorted(requeued_job_ids)},
                    )
                    reclaimed_sub_agent_ids = {
                        candidate.job_id
                        for candidate in requeue_candidates
                        if candidate.job_id in requeued_job_ids
                        and candidate.metadata.get("operation") == "sub_agent_async"
                    }
                    requeued_part_ids = sorted(
                        {
                            execution_call[1]
                            for candidate in requeue_candidates
                            if candidate.job_id in requeued_job_ids
                            and candidate.metadata.get("operation") in _BACKGROUND_COMPLETION_ROLES_BY_OPERATION
                            and (execution_call := candidate.execution_call()) is not None
                        }
                    )
                    if reclaimed_sub_agent_ids:
                        # Match canonical completion's conversation-before-request lock order. Include
                        # metadata conversations even when the owner request row is already missing.
                        reclaimed_conversation_ids = sorted(
                            {
                                candidate.config["conversation_id"]
                                for candidate in requeue_candidates
                                if candidate.job_id in reclaimed_sub_agent_ids
                                and isinstance(candidate.config.get("conversation_id"), str)
                                and candidate.config["conversation_id"]
                                and candidate.config["conversation_id"] == candidate.config["conversation_id"].strip()
                            }
                        )
                        await session.execute(
                            sa.text(
                                """
                                SELECT conversations.id
                                FROM conversations
                                WHERE conversations.id = ANY(CAST(:conversation_ids AS VARCHAR(255)[]))
                                   OR conversations.id IN (
                                       SELECT conversation_id
                                       FROM conversation_parts
                                       WHERE id = ANY(CAST(:part_ids AS VARCHAR(255)[]))
                                   )
                                ORDER BY conversations.id
                                FOR UPDATE
                                """
                            ),
                            {"conversation_ids": reclaimed_conversation_ids, "part_ids": requeued_part_ids},
                        )
                    if requeued_part_ids:
                        await session.execute(
                            sa.text(
                                """
                                UPDATE conversation_parts
                                SET status = 'queued'
                                WHERE id = ANY(CAST(:part_ids AS VARCHAR(255)[]))
                                """
                            ),
                            {"part_ids": requeued_part_ids},
                        )

                    reclaimed_sub_agent_rows = [
                        row for row in requeued_job_rows if str(row["id"]) in reclaimed_sub_agent_ids
                    ]
                    if reclaimed_sub_agent_rows:
                        from framework.services.response_write_fences import (
                            _RECLAIMED_NESTED_REQUEST_ERROR,
                            _RECLAIMED_NESTED_REQUEST_METADATA,
                            load_reclaimed_sub_agent_nested_requests_in_session,
                            reclaimed_sub_agent_nested_request_settlement_in_session,
                        )

                        nested_request_sources = await load_reclaimed_sub_agent_nested_requests_in_session(
                            session, reclaimed_sub_agent_rows, completed_at=now
                        )
                        for source in nested_request_sources:
                            async with reclaimed_sub_agent_nested_request_settlement_in_session(
                                session, source
                            ) as completed_at:
                                completed_part = await ExecutionService.complete_execution_part(
                                    part_id=source.request_id,
                                    output_data=None,
                                    error_info=_RECLAIMED_NESTED_REQUEST_ERROR,
                                    status="failed",
                                    extra_metadata=_RECLAIMED_NESTED_REQUEST_METADATA,
                                    completed_at=completed_at,
                                    session=session,
                                )
                            if completed_part is None:
                                raise ValueError(f"Reclaimed nested execution part not found: {source.request_id}")
                            changed_conversations.add((source.tenant_name, source.conversation_id))
                    recovered += len(requeued_job_ids)

            terminal_job_ids: set[str] = set()
            if terminal_candidates:
                terminal_result = await session.execute(
                    sa.text(
                        """
                        UPDATE batch_jobs AS jobs
                        SET status = recovered.status,
                            processed_items = CASE
                                WHEN recovered.abandonment_reason = 'stale_recovery_exhausted' THEN jobs.processed_items
                                ELSE recovered.processed_items END,
                            completed_at = :completed_at,
                            error = recovered.error,
                            claim_token = NULL,
                            claim_started_at = NULL,
                            lease_expires_at = NULL,
                            heartbeat_at = NULL,
                            abandonment_reason = recovered.abandonment_reason,
                            failed_attempts = jobs.failed_attempts + CASE
                                WHEN recovered.abandonment_reason = 'stale_recovery_exhausted' THEN 1 ELSE 0 END
                        FROM unnest(
                            CAST(:job_ids AS VARCHAR(255)[]),
                            CAST(:statuses AS VARCHAR(50)[]),
                            CAST(:processed_items AS INTEGER[]),
                            CAST(:errors AS TEXT[]),
                            CAST(:abandonment_reasons AS TEXT[])
                        ) AS recovered(id, status, processed_items, error, abandonment_reason)
                        WHERE jobs.id = recovered.id
                          AND jobs.status = 'processing'
                          AND jobs.lease_expires_at < :now
                        RETURNING jobs.id
                        """
                    ),
                    {
                        "job_ids": [candidate.job_id for candidate in terminal_candidates],
                        "statuses": [candidate.status for candidate in terminal_candidates],
                        "processed_items": [
                            candidate.item_count
                            if candidate.abandonment_reason == "stale_recovery_exhausted"
                            else candidate.total_items or candidate.item_count
                            for candidate in terminal_candidates
                        ],
                        "errors": [candidate.error for candidate in terminal_candidates],
                        "abandonment_reasons": [candidate.abandonment_reason for candidate in terminal_candidates],
                        "completed_at": now,
                        "now": now,
                    },
                )
                terminal_job_ids = {str(terminal_row.id) for terminal_row in terminal_result.fetchall()}
                skipped_terminal_ids = {candidate.job_id for candidate in terminal_candidates} - terminal_job_ids
                for skipped_job_id in sorted(skipped_terminal_ids):
                    logger.info(f"Skipping stale job {skipped_job_id} — processing lease changed (worker still alive?)")

            terminal_part_ids = sorted(
                {
                    execution_call[1]
                    for candidate in terminal_candidates
                    if candidate.job_id in terminal_job_ids
                    and candidate.metadata.get("operation") in _BACKGROUND_COMPLETION_ROLES_BY_OPERATION
                    and (execution_call := candidate.execution_call()) is not None
                }
            )
            request_rows_by_id: dict[str, Any] = {}
            if terminal_part_ids:
                request_result = await session.execute(
                    sa.text(
                        """
                        SELECT id, conversation_id, part_type, call_id, parent_call_id, root_call_id,
                               tool_name, started_at
                        FROM conversation_parts
                        WHERE id = ANY(CAST(:part_ids AS VARCHAR(255)[]))
                        """
                    ),
                    {"part_ids": terminal_part_ids},
                )
                request_rows_by_id = {str(request_row.id): request_row for request_row in request_result.fetchall()}

            from framework.services.response_write_fences import (
                load_recovered_job_settlements_in_session,
                recovered_job_settlement_in_session,
            )

            recovery_sources = await load_recovered_job_settlements_in_session(
                session,
                [
                    candidate.job_id
                    for candidate in terminal_candidates
                    if candidate.job_id in terminal_job_ids
                    and candidate.metadata.get("operation") in _BACKGROUND_COMPLETION_ROLES_BY_OPERATION
                    and candidate.execution_call() is not None
                ],
            )
            non_request_completions: dict[str, tuple[str, datetime]] = {}
            for candidate in terminal_candidates:
                if candidate.job_id not in terminal_job_ids:
                    continue
                recovered += 1
                # Only background tool and sub-agent jobs own an execution part by tool_call_id.
                role = _BACKGROUND_COMPLETION_ROLES_BY_OPERATION.get(candidate.metadata.get("operation"))
                execution_call = candidate.execution_call()
                if role is None or execution_call is None:
                    continue
                tool_call_id, part_id = execution_call
                recorded_completion_instant = candidate.last_item_processed_at
                request_row = request_rows_by_id.get(part_id)
                if request_row is not None:
                    if not is_execution_request_part_type(request_row.part_type):
                        raise ValueError("Recovered async job target is not an execution request")
                    request_conversation_id = request_row.conversation_id
                    if (
                        not isinstance(request_conversation_id, str)
                        or not request_conversation_id
                        or request_conversation_id != request_conversation_id.strip()
                    ):
                        raise ValueError("Recovered async job request row is missing a valid conversation_id")
                    status = candidate.status
                    if status is None:
                        raise AssertionError("Terminal recovery candidate is missing a terminal status")
                    background_result = _recovered_background_result(
                        status, candidate.response_item_rows, candidate.error
                    )
                    output_data = background_result_output_data(background_result)
                    error_info = None if status in {"completed", "cancelled"} else output_data
                    recovery_extra_metadata = background_result_extra_metadata(background_result)
                    completion_instant = recorded_completion_instant
                    if completion_instant is None:
                        # No item recorded when it was processed, so when this
                        # execution ended is genuinely unknown. Guessing would
                        # put a confident wrong number on the row, so the sweep
                        # time is used and the row says so: any reader of
                        # ``duration_ms`` can see it is a recovery artifact
                        # rather than a measurement.
                        completion_instant = now
                        recovery_extra_metadata = {
                            **(recovery_extra_metadata if recovery_extra_metadata is not None else {}),
                            "completed_at_source": "stale_recovery_sweep",
                        }
                    async with recovered_job_settlement_in_session(
                        session, recovery_sources[candidate.job_id]
                    ) as settled_at:
                        if settled_at is None:
                            logger.warning(
                                "Recovered background job has no retained transcript target",
                                event="batch.recovered_source_target_missing",
                                data={"job_id": candidate.job_id, "part_id": part_id},
                            )
                            continue
                        completed_part = await ExecutionService.complete_execution_part(
                            part_id=part_id,
                            output_data=output_data,
                            error_info=error_info,
                            status=status,
                            extra_metadata=recovery_extra_metadata,
                            completed_at=completion_instant,
                            session=session,
                        )
                    if completed_part is None:
                        raise ValueError(f"Background execution part not found: {part_id}")
                    metadata_tenant_id = candidate.metadata.get("tenant_id")
                    changed_conversations.add(
                        (
                            metadata_tenant_id if isinstance(metadata_tenant_id, str) else tenant_id,
                            str(request_row.conversation_id),
                        )
                    )
                    if status in {"completed", "failed"}:
                        display_name = candidate.config.get("display_name")
                        trigger_display = (
                            f"{display_name} completed"
                            if isinstance(display_name, str) and display_name
                            else f"Background {role} completed"
                        )
                        follow_up_payload = build_background_completion_follow_up_payload(
                            job_id=candidate.job_id,
                            conversation_id=request_conversation_id,
                            role=role,
                            tool_name=request_row.tool_name,
                            tool_call_id=tool_call_id,
                            success=status == "completed",
                            result=background_result,
                            trigger_display=trigger_display,
                            knowledge_base_scope=knowledge_base_scope_from_async_job_config(candidate.config),
                        )
                        if candidate.config["parent_call_id"] == candidate.config["root_call_id"]:
                            from framework.services.background_follow_up_jobs import (
                                BackgroundCompletion,
                                persist_background_completion_receipt_in_session,
                            )

                            await persist_background_completion_receipt_in_session(
                                session,
                                completion=BackgroundCompletion.model_validate(follow_up_payload),
                                config=candidate.config,
                                status=status,
                            )
                        outbox_id = await enqueue_outbox_in_session(
                            session,
                            HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP,
                            follow_up_payload,
                        )
                        follow_up_outbox_rows.append((outbox_id, follow_up_payload))
                else:
                    if candidate.status is None:
                        raise AssertionError("Terminal recovery candidate is missing a terminal status")
                    non_request_completions[part_id] = (
                        candidate.status,
                        recorded_completion_instant if recorded_completion_instant is not None else now,
                    )

            if non_request_completions:
                # One statement carrying each part's own completion instant, so
                # a sweep that settles several crashed jobs does not stamp them
                # all with the moment it happened to run.
                await session.execute(
                    sa.text(
                        """
                        UPDATE conversation_parts AS parts
                        SET status = recovered.status,
                            completed_at = COALESCE(parts.completed_at, recovered.completed_at)
                        FROM unnest(
                            CAST(:part_ids AS VARCHAR(255)[]),
                            CAST(:statuses AS VARCHAR(50)[]),
                            CAST(:completed_ats AS TIMESTAMPTZ[])
                        ) AS recovered(id, status, completed_at)
                        WHERE parts.id = recovered.id
                        """
                    ),
                    {
                        "part_ids": list(non_request_completions),
                        "statuses": [status for status, _instant in non_request_completions.values()],
                        "completed_ats": [instant for _status, instant in non_request_completions.values()],
                    },
                )

            await session.commit()
            for outbox_id, payload in follow_up_outbox_rows:
                try:
                    schedule_outbox_apply(outbox_id, HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, payload)
                except (ValueError, TypeError, RuntimeError) as exc:
                    logger.warning(
                        "Failed to schedule recovered background follow-up outbox apply",
                        data={"outbox_id": outbox_id, "job_id": payload.get("job_id"), "error": str(exc)},
                    )
            for changed_tenant_id, changed_conversation_id in changed_conversations:
                await notify_conversation_stream_changed(changed_conversation_id, tenant_id=changed_tenant_id)
            return recovered
        except Exception:
            await session.rollback()
            raise


__all__ = [
    "current_job_claim",
    "job_claim_scope",
    "ASYNC_JOB_OPERATIONS",
    "ASYNC_JOB_RUNNING_STATUSES",
    "ASYNC_JOB_TERMINAL_STATUSES",
    "SELF_MANAGED_JOB_MARKER",
    "FAIL_ON_STALE_RECOVERY_POLICY",
    "SUB_AGENT_ASYNC_JOB_ID_PREFIX",
    "TOOL_ASYNC_JOB_ID_PREFIX",
    "BatchJobAlreadyExists",
    "BatchJobClaimLost",
    "BatchJobOwnership",
    "ProviderPollOwnership",
    "SubmittedProviderJobClaim",
    "RetryProcessingOutcome",
    "JobMetadata",
    "async_job_id",
    "sub_agent_async_job_id",
    "PendingJobItem",
    "is_running_async_job_status",
    "is_terminal_async_job_status",
    "is_internal_wake_operation",
    "parse_job_metadata",
    "parse_metadata_dict",
    "public_async_job_status",
    "validate_async_job_access",
    "create_job",
    "create_claimed_job",
    "create_job_in_session",
    "claim_job_in_session",
    "count_item_statuses",
    "count_kb_ingest_outcomes",
    "count_results",
    "delete_job",
    "find_job_by_idempotency_key",
    "get_batch_queue_depth",
    "get_failed_items",
    "get_pending_items",
    "claim_submitted_provider_jobs",
    "increment_child_message_wake_count_in_session",
    "mark_async_job_terminal_in_session",
    "mark_processing",
    "fail_queued_job_if_generation",
    "defer_queued_job_if_generation",
    "fail_unfinished_job_if_stale",
    "mark_completed",
    "mark_failed",
    "mark_provider_batch_submitted",
    "checkpoint_provider_batch_submission_intent",
    "mark_cancelled",
    "cancel_processing_sub_agent",
    "complete_provider_batch_poll",
    "fail_provider_batch_poll",
    "cancel_provider_batch_poll",
    "release_provider_poll_lease",
    "run_with_processing_lease",
    "run_with_provider_poll_lease",
    "save_results",
    "lock_processing_claim_in_session",
    "reset_failed_job_to_queued",
    "reset_failed_job_to_queued_in_session",
    "get_status",
    "get_results",
    "get_job",
    "get_pending_jobs",
    "list_jobs",
    "recover_stale_async_jobs",
    "recover_stale_batch_jobs",
    "refresh_processing_lease",
    "refresh_provider_poll_lease",
    "verify_provider_poll_ownership",
    "defer_processing_job",
]
