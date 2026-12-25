"""Shared contract of the background sub-agent tools.

``message_agent`` task recipients, ``get_agent_progress`` and ``stop_agent`` act on
a background job the calling agent dispatched; parent recipients act on the
calling sub-agent's own job. Their canonical and direct replay tools resolve
that job here, fail closed when runtime identity is missing, and share one error vocabulary:

- ``TASK_NOT_FOUND``: no such task in the caller's scope. Other users', agents'
  and conversations' tasks read the same, so the error is no existence oracle;
  it lists the caller's own runnable tasks instead.
- ``TASK_NOT_RUNNING``: a write to a task that already finished and cannot be
  continued (stopped, failed, or already continued by a successor task).
- ``NOT_BACKGROUND_SUB_AGENT``: a parent recipient outside a background run.
- ``CANCELLATION_UNAVAILABLE``: a stop that could not be delivered.
- ``MISSING_CONTEXT``: no authenticated user, agent or conversation.

Every code is non-retryable within a turn and is logged as ``<tool>.rejected``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal, NoReturn, NotRequired, TypedDict
import uuid

from pydantic import Field
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core import conversation_part_store
from agentflow_core.batch.async_job_payloads import ASYNC_JOB_HEARTBEAT_INTERVAL_SECONDS
from agentflow_core.batch.job_cancellation import mark_cancelled
from agentflow_core.batch.job_store import (
    get_status,
    increment_child_message_wake_count_in_session,
    is_running_async_job_status,
    is_terminal_async_job_status,
    public_async_job_status,
    validate_async_job_access,
)
from agentflow_core.batch.subtree_cancellation import (
    enqueue_subtree_cancellation_job_in_session,
    fence_subtree_deliveries_in_session,
    has_unfinished_background_descendants,
    require_background_source_not_stopped,
    schedule_subtree_cancellation,
    subtree_cancellation_succeeded,
)
from agentflow_core.batch.wake_throttle import (
    conversation_wake_budget,
    increment_conversation_wake_count_in_session,
)
from agentflow_core.cancellation import cancel_call, queue_call_cancellation
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.conversations.sub_agent_continuation import SubAgentJob
from agentflow_core.database import conversation_part_queries
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import (
    get_current_tenant,
    get_database,
    resolved_tenant_name,
    tenant_session_scope,
    tenant_write_scope,
)
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.database.job_control.job_identity import sub_agent_async_job_id
from agentflow_core.database.migration_models import BatchJob, Conversation, ConversationPart
from agentflow_core.database.outbox_contract import HANDLER_TRIGGER_CHILD_MESSAGE_WAKE, WriterIntentTarget
from agentflow_core.database.response_write_fences import capture_current_writer_in_session
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.model_policy_snapshot import RuntimeModelPolicyOverlay
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution.runtime_budget_snapshot import capture_current_runtime_budget_context_payload
from agentflow_core.execution.runtime_context import ToolRuntimeContext
from agentflow_core.execution.runtime_partition import current_runtime_scope_partition
from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from agentflow_core.execution_contract import PENDING_EXECUTION_STATUSES
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.outbox_service import enqueue_outbox_in_session, schedule_outbox_apply
from agentflow_core.plugins.knowledge_scope import KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY, KnowledgeBaseScopeProjection
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.datetime_utils import as_utc_aware
from agentflow_core.utils.db_session import session_scope, write_scope
from agentflow_core.utils.json_types import JsonObject

logger = get_logger()

TASK_NOT_FOUND = "TASK_NOT_FOUND"
TASK_NOT_RUNNING = "TASK_NOT_RUNNING"
NOT_BACKGROUND_SUB_AGENT = "NOT_BACKGROUND_SUB_AGENT"
CANCELLATION_UNAVAILABLE = "CANCELLATION_UNAVAILABLE"
MISSING_CONTEXT = "MISSING_CONTEXT"
VALIDATION_ERROR = "VALIDATION_ERROR"

# Keep the not-found catalog small enough for the standard error envelope;
# ``available_tasks_total`` and ``available_tasks_truncated`` expose the tail.
AVAILABLE_TASK_LIMIT = 5
_SUB_AGENT_OPERATION = "sub_agent_async"

MESSAGE_MAX_CHARS = 4000
TASK_ID_MAX_CHARS = 210
# Per-delegation cap on how many times a running child may wake its parent.
# Free-form child<->parent exchange can otherwise ping-pong forever (child wakes
# parent -> parent messages child -> child wakes parent -> ...).
CHILD_MESSAGE_WAKE_BUDGET = 12
STOP_REASON = "Stopped by parent agent"
# The UI run-stop confirm loop: up to 4 reads, 0.25 s apart.
STOP_CONFIRM_ATTEMPTS = 4
STOP_CONFIRM_POLL_SECONDS = 0.25

AgentMessage = Annotated[str, Field(min_length=1, max_length=MESSAGE_MAX_CHARS, pattern=r"\S")]
# Length-bounded but not pattern-checked: a wrong id (often an agent's name)
# must reach the lookup, whose TASK_NOT_FOUND lists the ids the caller can use.
BackgroundTaskId = Annotated[str, Field(min_length=1, max_length=TASK_ID_MAX_CHARS)]


class StopAgentResult(TypedDict):
    """``stop_agent``'s tool result: whether a stop was issued, the public status and whether it is confirmed."""

    task_id: str
    stopped: bool
    status: str
    confirmed: NotRequired[bool]
    note: NotRequired[str]


def raise_task_error(
    tool_name: str,
    error_type: str,
    message: str,
    *,
    task_id: str | None = None,
    details: JsonObject | None = None,
) -> NoReturn:
    """Log ``<tool>.rejected`` and raise the non-retryable, redacted tool error."""
    logger.info(
        f"{tool_name} rejected: {error_type}",
        event=f"{tool_name}.rejected",
        data={"error_type": error_type, "task_id": task_id},
    )
    raise ToolError(
        redact_text(message),
        tool_name=tool_name,
        error_type=error_type,
        is_retryable=False,
        details=details,
    )


@dataclass(frozen=True)
class RuntimeScope:
    """The authenticated caller a background-task tool acts for."""

    user_id: str
    tenant_id: str
    agent_id: str
    conversation_id: str


def require_runtime_scope(runtime: ToolRuntimeContext, tool_name: str) -> RuntimeScope:
    """The runtime's user, tenant, agent and conversation; ``MISSING_CONTEXT`` when any is absent."""
    user_id = runtime.identity.user_id
    tenant_id = runtime.identity.tenant_id
    agent_id = runtime.identity.agent_id
    conversation_id = runtime.conversation.conversation_id
    if not user_id or not tenant_id or not agent_id or not conversation_id:
        raise_task_error(
            tool_name,
            MISSING_CONTEXT,
            f"{tool_name} requires an authenticated user, agent and conversation.",
        )
    if not runtime.execution.parent_call_id or not runtime.execution.root_call_id:
        raise_task_error(tool_name, MISSING_CONTEXT, f"{tool_name} requires an executing parent agent.")
    return RuntimeScope(user_id=user_id, tenant_id=tenant_id, agent_id=agent_id, conversation_id=conversation_id)


def _sub_agent_job(
    task_id: str,
    job: dict[str, Any],
    config: dict[str, Any],
    metadata: dict[str, Any],
) -> SubAgentJob:
    root_call_id = config.get("root_call_id")
    return SubAgentJob(
        task_id=task_id,
        raw_status=str(job["status"]),
        job=job,
        conversation_id=config["conversation_id"],
        tool_call_id=config["tool_call_id"],
        tool_name=config["tool_name"],
        root_call_id=root_call_id if isinstance(root_call_id, str) and root_call_id else None,
        config=config,
        model_policy_overlay=(
            RuntimeModelPolicyOverlay.from_payload(metadata["model_policy_overlay"])
            if "model_policy_overlay" in metadata
            else None
        ),
        has_model_policy_overlay="model_policy_overlay" in metadata,
        runtime_scope_snapshot=RuntimeScopeSnapshot.from_payload(metadata.get("runtime_scope_snapshot")),
        has_runtime_scope_snapshot="runtime_scope_snapshot" in metadata,
    )


def owned_background_jobs(
    scope: RuntimeScope, runtime: ToolRuntimeContext, *, operations: tuple[str, ...]
) -> sa.Select:
    """One authority predicate for lookup and the bounded not-found catalog."""
    config = BatchJob.job_metadata["config"]
    parent = runtime.execution.parent_call_id
    root = runtime.execution.root_call_id
    calling_attempt = BatchJob.__table__.alias("calling_attempt")
    delegating_attempt = BatchJob.__table__.alias("delegating_attempt")
    parent_conversation_id = (
        sa.select(
            sa.func.coalesce(calling_attempt.c.metadata["config"]["delegation_task_id"].astext, calling_attempt.c.id)
        )
        .where(
            calling_attempt.c.id == runtime.execution.background_task_id,
            calling_attempt.c.created_by_user_id == scope.user_id,
            calling_attempt.c.operation == _SUB_AGENT_OPERATION,
            calling_attempt.c.metadata["config"]["conversation_id"].astext == scope.conversation_id,
            calling_attempt.c.metadata["config"]["tool_call_id"].astext == parent,
        )
        .scalar_subquery()
    )
    parent_calls = sa.select(delegating_attempt.c.metadata["config"]["tool_call_id"].astext).where(
        delegating_attempt.c.created_by_user_id == scope.user_id,
        delegating_attempt.c.operation == _SUB_AGENT_OPERATION,
        delegating_attempt.c.metadata["config"]["conversation_id"].astext == scope.conversation_id,
        sa.func.coalesce(delegating_attempt.c.metadata["config"]["delegation_task_id"].astext, delegating_attempt.c.id)
        == parent_conversation_id,
    )
    parent_scope = (
        config["parent_call_id"].astext == config["root_call_id"].astext
        if parent == root
        else sa.or_(
            sa.and_(config["parent_call_id"].astext == parent, config["root_call_id"].astext == root),
            config["parent_call_id"].astext.in_(parent_calls),
        )
    )
    return (
        sa.select(
            BatchJob.id,
            BatchJob.created_by_user_id,
            BatchJob.status,
            BatchJob.total_items,
            BatchJob.processed_items,
            BatchJob.created_at,
            BatchJob.started_at,
            BatchJob.claim_started_at,
            BatchJob.heartbeat_at,
            BatchJob.lease_expires_at,
            BatchJob.completed_at,
            BatchJob.error,
            BatchJob.job_metadata.label("metadata"),
        )
        .join(Conversation, Conversation.id == config["conversation_id"].astext)
        .where(
            # The bound database is the tenant: a caller naming another tenant owns nothing here.
            sa.true() if scope.tenant_id == resolved_tenant_name() else sa.false(),
            BatchJob.created_by_user_id == scope.user_id,
            BatchJob.operation.in_(operations),
            config["agent_id"].astext == scope.agent_id,
            Conversation.id == scope.conversation_id,
            Conversation.scope_partition_key.is_not_distinct_from(current_runtime_scope_partition()),
            sa.or_(
                Conversation.owner_user_id == scope.user_id,
                ConversationGrantStore.conversation_grant_exists(user_id=scope.user_id, required_access_level="editor"),
            ),
            parent_scope,
            *(
                sa.and_(
                    sa.func.jsonb_typeof(config[key]) == "string",
                    sa.func.btrim(config[key].astext) != "",
                    sa.func.btrim(config[key].astext) == config[key].astext,
                )
                for key in (
                    "agent_id",
                    "conversation_id",
                    "tool_call_id",
                    "tool_name",
                    "parent_call_id",
                    "root_call_id",
                )
            ),
        )
    )


async def raise_task_not_found(
    tool_name: str,
    task_id: str,
    scope: RuntimeScope,
    runtime: ToolRuntimeContext,
    *,
    session: AsyncSession | None = None,
) -> NoReturn:
    """List only currently authorized runnable tasks; one bounded window-count query."""
    stmt = (
        owned_background_jobs(scope, runtime, operations=(_SUB_AGENT_OPERATION,))
        .with_only_columns(
            BatchJob.id.label("task_id"),
            BatchJob.job_metadata["config"]["tool_name"].astext.label("tool_name"),
            sa.func.count().over().label("total_count"),
            maintain_column_froms=True,
        )
        .where(BatchJob.status.in_(("queued", "processing")))
        .order_by(BatchJob.created_at.desc(), BatchJob.id)
        .limit(AVAILABLE_TASK_LIMIT)
    )
    async with tenant_session_scope(session) as read_session:
        rows = (await read_session.execute(stmt)).mappings().all()
    total = rows[0]["total_count"] if rows else 0
    available = [{"task_id": row["task_id"], "tool_name": row["tool_name"]} for row in rows]
    available.sort(key=lambda entry: entry["task_id"])
    truncated = total > len(available)
    if available:
        listed = ", ".join(
            f"{entry['task_id']} ({entry['tool_name']})" if entry.get("tool_name") else entry["task_id"]
            for entry in available
        )
        shown = f" (showing {len(available)} of {total})" if truncated else ""
        catalog = f"Your runnable tasks in this conversation{shown}: {listed}."
    else:
        catalog = "You have no queued or running background tasks in this conversation."
    raise_task_error(
        tool_name,
        TASK_NOT_FOUND,
        f"Background task not found: {task_id!r}. Pass the exact task_id from the delegation result, not an "
        f"agent name. {catalog}",
        task_id=task_id,
        details={
            "requested_task_id": task_id,
            "available_tasks": available,
            "available_tasks_total": total,
            "available_tasks_truncated": truncated,
        },
    )


async def load_owned_sub_agent_job(
    task_id: str,
    runtime: ToolRuntimeContext,
    *,
    tool_name: str,
    session: AsyncSession | None = None,
    for_update: bool = False,
) -> SubAgentJob:
    """Resolve a background sub-agent job the calling agent dispatched in this conversation.

    A missing job and a job owned by another user, agent or conversation both
    raise ``TASK_NOT_FOUND``.
    """
    scope = require_runtime_scope(runtime, tool_name)
    addressed = (
        owned_background_jobs(scope, runtime, operations=(_SUB_AGENT_OPERATION,))
        .where(BatchJob.id == task_id)
        .cte("addressed_child")
    )
    statement = owned_background_jobs(scope, runtime, operations=(_SUB_AGENT_OPERATION,)).join(
        addressed,
        BatchJob.id == sa.func.coalesce(addressed.c.metadata["config"]["current_task_id"].astext, addressed.c.id),
    )
    if for_update:
        statement = statement.with_for_update(of=BatchJob)
    async with session_scope(await get_database(), session) as scoped:
        row = (await scoped.execute(statement)).mappings().first()
    if row is None:
        await raise_task_not_found(tool_name, task_id, scope, runtime, session=session)
    job = dict(row)
    try:
        metadata = validate_async_job_access(
            job,
            scope.user_id,
            required_operation=_SUB_AGENT_OPERATION,
            expected_agent_id=scope.agent_id,
            expected_conversation_id=scope.conversation_id,
            required_config_fields=("agent_id", "conversation_id", "tool_call_id", "tool_name"),
        )
    except (PermissionError, ValueError):
        await raise_task_not_found(tool_name, task_id, scope, runtime, session=session)
    return _sub_agent_job(job["id"], job, metadata["config"], metadata)


async def load_own_background_job(runtime: ToolRuntimeContext, *, tool_name: str) -> SubAgentJob:
    """Resolve the calling sub-agent's own background job (``message_parent``).

    The runtime carries the job id only in a background delegated run, and it
    must match the job id derived from the sub-agent's own execution call id.
    """
    task_id = runtime.execution.background_task_id
    child_call_id = runtime.execution.parent_call_id
    conversation_id = runtime.conversation.conversation_id
    if (
        task_id is None
        or child_call_id is None
        or conversation_id is None
        or sub_agent_async_job_id(conversation_id, child_call_id) != task_id
    ):
        raise_task_error(
            tool_name,
            NOT_BACKGROUND_SUB_AGENT,
            "Messaging a parent requires a background sub-agent. You are running blocking or as the root agent: "
            "put this in your final answer instead.",
        )
    user_id = runtime.identity.user_id
    if not user_id or not conversation_id:
        raise_task_error(
            tool_name,
            MISSING_CONTEXT,
            f"{tool_name} requires an authenticated user, agent and conversation.",
            task_id=task_id,
        )
    not_found_message = (
        f"Your background task record was not found: {task_id!r}. Nothing was sent; put anything the parent "
        "needs in your final answer."
    )
    job = await get_status(task_id)
    if job is None or job.get("created_by_user_id") != user_id:
        raise_task_error(tool_name, TASK_NOT_FOUND, not_found_message, task_id=task_id)
    try:
        metadata = validate_async_job_access(
            job,
            user_id,
            required_operation=_SUB_AGENT_OPERATION,
            expected_conversation_id=conversation_id,
            required_config_fields=("conversation_id", "tool_call_id", "tool_name"),
        )
    except (PermissionError, ValueError):
        raise_task_error(tool_name, TASK_NOT_FOUND, not_found_message, task_id=task_id)
    config = metadata["config"]
    if config["tool_call_id"] != child_call_id:
        raise_task_error(tool_name, TASK_NOT_FOUND, not_found_message, task_id=task_id)
    return _sub_agent_job(task_id, job, config, metadata)


async def persist_parent_agent_message(
    *,
    session: AsyncSession,
    runtime: ToolRuntimeContext,
    task_id: str,
    conversation_id: str,
    content: str,
    parent_call_id: str,
    root_call_id: str | None,
    source_agent_name: str | None,
    started_at: datetime,
    part_id: str,
) -> ConversationPartData:
    """Source run -> recipient job/request -> current issuer -> seq/insert, in one transaction.

    The old child coordinates are hints, never authority. This is parent-authored
    input, not generated output owned by the child's original response root.
    """
    scope = require_runtime_scope(runtime, "message_agent")
    if conversation_id != scope.conversation_id or not isinstance(root_call_id, str) or not root_call_id:
        raise PermissionError("Parent input does not match its actual runtime")
    db = await get_database()
    config = BatchJob.job_metadata["config"]
    await require_background_source_not_stopped(
        session, conversation_id=conversation_id, root_call_id=root_call_id, user_id=scope.user_id
    )
    recipient = (
        (
            await session.execute(
                owned_background_jobs(scope, runtime, operations=(_SUB_AGENT_OPERATION,))
                .join(
                    ConversationPart,
                    sa.and_(
                        ConversationPart.conversation_id == config["conversation_id"].astext,
                        ConversationPart.call_id == config["tool_call_id"].astext,
                        ConversationPart.parent_call_id == config["parent_call_id"].astext,
                        ConversationPart.root_call_id == config["root_call_id"].astext,
                        ConversationPart.tool_name == config["tool_name"].astext,
                        ConversationPart.part_type == "sub_agent_request",
                        ConversationPart.replaced_at.is_(None),
                        ConversationPart.status.in_(PENDING_EXECUTION_STATUSES),
                    ),
                )
                .where(
                    BatchJob.id == task_id,
                    config["tool_call_id"].astext == parent_call_id,
                    config["root_call_id"].astext == root_call_id,
                )
                .with_for_update(read=True, of=(BatchJob, ConversationPart))
            )
        )
        .mappings()
        .one_or_none()
    )
    if recipient is None:
        await raise_task_not_found("message_agent", task_id, scope, runtime, session=session)
    if not is_running_async_job_status(recipient["status"]):
        raise_task_error(
            "message_agent",
            TASK_NOT_RUNNING,
            "The task is no longer running; nothing was sent.",
            task_id=task_id,
            details={"status": public_async_job_status(recipient["status"])},
        )
    issuer = await capture_current_writer_in_session(
        session, WriterIntentTarget(kind="scope", conversation_id=conversation_id)
    )
    if issuer.actor_id != scope.user_id or issuer.tenant_name != scope.tenant_id:
        raise PermissionError("Parent input does not belong to the actual current writer")
    seq = await ConversationPartStore(db).reserve_conversation_part_seq_block(conversation_id, 1, session=session)
    part = ConversationPartData(
        id=part_id,
        conversation_id=conversation_id,
        part_type="user",
        seq=seq,
        content=content,
        started_at=as_utc_aware(started_at),
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
        extra_metadata={
            "message_kind": "parent_agent_message",
            "source": "parent_agent",
            "source_agent_name": source_agent_name,
        },
    )
    created = await conversation_part_queries.insert_conversation_part_in_session(session, part, commit=False)
    return created


async def deliver_to_sub_agent(
    job: SubAgentJob,
    *,
    session: AsyncSession,
    message: str,
    runtime: ToolRuntimeContext,
    started_at: datetime,
    input_part: ConversationPartData | None = None,
) -> ConversationPartData:
    """Save ordinary conversation input in the addressed running scope."""
    db = await get_database()
    if input_part is not None:
        return await ConversationPartStore(db).create_conversation_part(
            input_part.model_copy(update={"parent_call_id": job.tool_call_id, "root_call_id": job.root_call_id}),
            session=session,
        )
    parent_agent = await AgentDefinitionStore(db).get_agent(require_runtime_scope(runtime, "message_agent").agent_id)
    source_agent_name = parent_agent.name if parent_agent is not None else None

    return await persist_parent_agent_message(
        session=session,
        runtime=runtime,
        task_id=job.task_id,
        conversation_id=job.conversation_id,
        content=message,
        parent_call_id=job.tool_call_id,
        root_call_id=job.root_call_id,
        source_agent_name=source_agent_name,
        started_at=started_at,
        part_id=f"msg_{uuid.uuid4().hex[:12]}",
    )


async def _persist_child_message_in_scope(
    *,
    conversation_id: str,
    recipient_task_id: str,
    child_call_id: str,
    root_call_id: str | None,
    sub_agent_name: str | None,
    message: str,
    seq: int,
    session: Any,
) -> Any:
    """Persist the child→parent message inside the child's own execution scope.

    Scoped under ``parent_call_id == child_call_id`` so it nests in that
    sub-agent's container transcript and never appears in the root timeline
    (root timeline parts have ``parent_call_id`` None). The separate root-scope
    ``ui_hidden`` wake seed carries the same words to the parent.
    """
    return await ExecutionService.record_agent_text_segment(
        conversation_id=conversation_id,
        call_id=child_call_id,
        parent_call_id=child_call_id,
        root_call_id=root_call_id,
        content=message,
        seq=seq,
        status="completed",
        extra_metadata={
            "message_kind": "child_agent_message",
            "recipient_task_id": recipient_task_id,
            "source": "sub_agent",
            "message_direction": "to_parent",
            "sub_agent_name": sub_agent_name,
        },
        session=session,
    )


async def _reserve_parent_message_wake(
    session: Any, *, conversation_id: str, child_call_id: str, job_id: str
) -> str | None:
    """Reserve one parent wake inside the publication transaction, or return the rejection note."""
    wake_count = await increment_child_message_wake_count_in_session(session, job_id)
    if wake_count > CHILD_MESSAGE_WAKE_BUDGET:
        logger.warning(
            "Child→parent wake budget exhausted; message dropped and parent not woken",
            event="message_parent.budget_exhausted",
            data={
                "budget_scope": "task",
                "task_id": job_id,
                "child_call_id": child_call_id,
                "wake_count": wake_count,
                "budget": CHILD_MESSAGE_WAKE_BUDGET,
            },
        )
        return (
            "Message not sent: this task has reached its parent-message budget. Stop messaging the parent, "
            "finish your work, and let it complete."
        )
    conversation_wake_count = await increment_conversation_wake_count_in_session(
        session, conversation_id=conversation_id
    )
    aggregate_budget = conversation_wake_budget()
    if conversation_wake_count > aggregate_budget:
        logger.warning(
            "Conversation parent-message wake budget exhausted; message dropped and parent not woken",
            event="message_parent.budget_exhausted",
            data={
                "budget_scope": "conversation",
                "task_id": job_id,
                "conversation_id": conversation_id,
                "child_call_id": child_call_id,
                "conversation_wake_count": conversation_wake_count,
                "budget": aggregate_budget,
            },
        )
        return (
            "Message not sent: this conversation has reached its aggregate parent-message budget across all "
            "sub-agents. Stop messaging the parent, finish your work, and let it complete."
        )
    return None


class ParentMessageReceipt(TypedDict):
    """The child's view of one child-to-parent message: whether it was sent, and why not."""

    sent: bool
    task_id: str
    note: str


class ParentMessageRefused(Exception):
    """The parent-message budgets refused a message; ``note`` is the refusal the sub-agent reads."""

    def __init__(self, note: str) -> None:
        super().__init__(note)
        self.note = note


async def deliver_to_parent(
    job: SubAgentJob,
    *,
    message: str,
    tenant_id: str,
    user_id: str,
    observed_seqs: list[int],
    knowledge_base_scope: KnowledgeBaseScopeProjection | None,
    session: AsyncSession | None = None,
) -> ParentMessageReceipt:
    """Publish ordinary input and its recoverable wake atomically, without waiting for a reply.

    A caller-provided ``session`` joins the caller's open transaction: the message and its wake intent commit with
    the caller, the outbox worker applies the wake, and a budget refusal raises ``ParentMessageRefused`` so the
    caller rolls back the reserved counters. An owned transaction rolls them back and returns ``sent: False``.
    """
    if tenant_id != get_current_tenant():
        raise ValueError("Parent-message publication must target the active tenant database")
    job_id = job.task_id
    child_call_id = job.tool_call_id
    conversation_id = job.conversation_id
    root_call_id = job.root_call_id
    sub_agent_name = job.tool_name
    if not job.has_model_policy_overlay:
        raise ValueError("Cannot wake a parent from a legacy sub-agent job without its model-policy projection")
    if not job.has_runtime_scope_snapshot:
        raise ValueError("Cannot wake a parent from a legacy sub-agent job without its runtime-scope snapshot")

    db = await get_database()
    try:
        async with write_scope(db, session) as write_session:
            # Both counters, the message and the wake intent commit together.
            # A refusal or failed publication returns both reservations.
            rejection = await _reserve_parent_message_wake(
                write_session, conversation_id=conversation_id, child_call_id=child_call_id, job_id=job_id
            )
            if rejection is not None:
                raise ParentMessageRefused(rejection)
            message_seq = await conversation_part_store.reserve_conversation_part_seq_block(
                conversation_id, block_size=1, session=write_session
            )
            persisted = await _persist_child_message_in_scope(
                recipient_task_id=job.conversation_task_id,
                conversation_id=conversation_id,
                child_call_id=child_call_id,
                root_call_id=root_call_id,
                sub_agent_name=sub_agent_name,
                message=message,
                seq=message_seq,
                session=write_session,
            )
            # The saved message is the wake's only content source; the intent carries its id.
            wake_payload: dict[str, Any] = {
                "user_id": user_id,
                "job_id": job_id,
                "conversation_id": conversation_id,
                "message_part_id": persisted.id,
            }

            wake_payload["budget_context"] = capture_current_runtime_budget_context_payload()
            if knowledge_base_scope is not None:
                wake_payload[KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY] = knowledge_base_scope.to_payload()
            wake_payload["model_policy_overlay"] = (
                job.model_policy_overlay.to_payload() if job.model_policy_overlay is not None else None
            )
            wake_payload["runtime_scope_snapshot"] = (
                job.runtime_scope_snapshot.to_payload() if job.runtime_scope_snapshot is not None else None
            )
            wake_outbox_id = await enqueue_outbox_in_session(
                write_session,
                HANDLER_TRIGGER_CHILD_MESSAGE_WAKE,
                wake_payload,
            )
    except ParentMessageRefused as refused:
        if session is not None:
            raise
        return {"sent": False, "task_id": job_id, "note": refused.note}

    observed_seqs.append(persisted.seq)
    if session is not None:
        return {"sent": True, "task_id": job.conversation_task_id, "note": "Message sent to the parent."}

    # Persisting the child transcript row and wake intent in one transaction
    # prevents a process death from leaving a delivered child message with no
    # recoverable parent wake. Inline apply remains only the low-latency path;
    # the outbox worker retries the committed row after a crash or handler error.
    try:
        schedule_outbox_apply(
            wake_outbox_id,
            HANDLER_TRIGGER_CHILD_MESSAGE_WAKE,
            wake_payload,
        )
    except (ValueError, TypeError, RuntimeError) as exc:
        logger.warning(
            "Failed to schedule inline child→parent wake; durable outbox worker will retry",
            event="message_parent.wake_schedule_failed",
            data={"task_id": job_id, "conversation_id": conversation_id, "error": redact_text(str(exc))},
        )
    return {
        "sent": True,
        "task_id": job.conversation_task_id,
        "note": "Message sent to the parent.",
    }


RetainedStopState = Literal["stopping", "unconfirmed", "stopped"]
# Why a retained Stop that is not yet ``stopped`` is reported as ``cancellation_requested``.
UNFINISHED_STOP_NOTES: dict[RetainedStopState, str] = {
    "stopping": "Stop is recorded; unfinished work is stopping.",
    "unconfirmed": "The stop could not be confirmed; some of the work may still be running.",
}


async def _retained_stop(session: AsyncSession, task_id: str, scope: RuntimeScope) -> sa.Row[Any] | None:
    """The Stop job that closed this delegated conversation: the call it covers, its status and whether it succeeded."""
    anchor = BatchJob.__table__.alias("conversation_anchor")
    parent_call_id = BatchJob.job_metadata["config"]["parent_call_id"].astext
    return (
        await session.execute(
            sa.select(
                parent_call_id.label("call_id"),
                BatchJob.status,
                subtree_cancellation_succeeded().label("succeeded"),
            )
            .where(
                anchor.c.id == task_id,
                anchor.c.created_by_user_id == scope.user_id,
                BatchJob.created_by_user_id == scope.user_id,
                BatchJob.operation == "subtree_cancellation",
                BatchJob.job_metadata["config"]["close_conversation"].as_boolean().is_(True),
                BatchJob.job_metadata["config"]["conversation_id"].astext == scope.conversation_id,
                parent_call_id == anchor.c.metadata["config"]["tool_call_id"].astext,
            )
            .limit(1)
        )
    ).one_or_none()


async def retained_stop_state(session: AsyncSession, task_id: str, scope: RuntimeScope) -> RetainedStopState | None:
    """How far the Stop that closed this delegated conversation got; ``None`` when none did.

    The Stop job marks descendant rows cancelled before it signals their runs, so those rows alone cannot show that
    the work halted; a job that succeeded waited for every run to halt. ``unconfirmed`` means the job ended without
    showing that.
    """
    stop = await _retained_stop(session, task_id, scope)
    if stop is None:
        return None
    if not is_terminal_async_job_status(stop.status):
        return "stopping"
    if not stop.succeeded or await has_unfinished_background_descendants(
        session,
        conversation_id=scope.conversation_id,
        parent_call_id=stop.call_id,
        tenant_id=scope.tenant_id,
        user_id=scope.user_id,
    ):
        return "unconfirmed"
    return "stopped"


async def delegated_conversation_is_stopped(session: AsyncSession, task_id: str, scope: RuntimeScope) -> bool:
    """A retained Stop intent closes input without rewriting a completed turn's result."""
    return (await _retained_stop(session, task_id, scope)) is not None


async def _close_finished_conversation(
    job: SubAgentJob, scope: RuntimeScope, *, session: AsyncSession | None = None
) -> StopAgentResult | tuple[str, dict[str, Any]]:
    """Close a finished task's delegated conversation that still has unfinished descendants.

    Returns the Stop result when nothing is left to enqueue, else the enqueued subtree-cancellation job, which the
    caller schedules after the transaction commits.
    """
    async with tenant_write_scope(session) as write_session:
        anchor = await write_session.scalar(
            sa.select(BatchJob.job_metadata).where(BatchJob.id == job.conversation_task_id).with_for_update()
        )
        if anchor is None:
            raise ValueError("Delegated conversation address is missing")
        stop_state = await retained_stop_state(write_session, job.conversation_task_id, scope)
        if stop_state == "stopped":
            return _already_finished_stop_result(job.task_id, job.raw_status)
        if stop_state is not None:
            return {
                "task_id": job.conversation_task_id,
                "stopped": True,
                "status": "cancellation_requested",
                "confirmed": False,
                "note": UNFINISHED_STOP_NOTES[stop_state],
            }
        parent_call_id = anchor["config"]["tool_call_id"]
        unfinished = await has_unfinished_background_descendants(
            write_session,
            conversation_id=job.conversation_id,
            parent_call_id=parent_call_id,
            tenant_id=scope.tenant_id,
            user_id=scope.user_id,
        )
        if not unfinished:
            return _already_finished_stop_result(job.task_id, job.raw_status)
        return await enqueue_subtree_cancellation_job_in_session(
            write_session,
            tenant_id=scope.tenant_id,
            user_id=scope.user_id,
            conversation_id=job.conversation_id,
            parent_call_id=parent_call_id,
            close_conversation=True,
        )


async def stop_agent_job(job: SubAgentJob, scope: RuntimeScope) -> StopAgentResult:
    """Stop a background child the way the UI run-stop path does; ``stopped: false`` only for a finished task.

    A queued task is cancelled on its row. A running one gets ``cancel_call``, and only that delivered stop is
    confirmed, by polling the row the stopped run writes. When ``cancel_call`` cannot deliver (the run is in
    another process and Redis is unavailable, or its call is not registered) a task that finished meanwhile is
    reported as finished; otherwise an owner-scoped stop marker is queued and the row is cancelled, which the
    run's lease heartbeat observes, so the stop is ``cancellation_requested`` and unconfirmed. Only when the
    row cannot be cancelled is the stop ``CANCELLATION_UNAVAILABLE``.
    """
    raw_status = job.raw_status
    if is_terminal_async_job_status(raw_status):
        closed = await _close_finished_conversation(job, scope)
        if isinstance(closed, dict):
            return closed
        stop_id, payload = closed
        schedule_subtree_cancellation(stop_id, payload, tenant_id=scope.tenant_id, user_id=scope.user_id)
        return {
            "task_id": job.conversation_task_id,
            "stopped": True,
            "status": "cancellation_requested",
            "confirmed": False,
        }

    if raw_status == "queued":
        if await mark_cancelled(job.task_id, STOP_REASON):
            _log_stopped(job.task_id, confirmed=True)
            return {
                "task_id": job.task_id,
                "stopped": True,
                "status": "cancelled",
                "confirmed": True,
                "note": "Queued sub-agent cancelled before it started.",
            }
        # It left the queue while we looked: it either finished or started.
        raw_status = await _current_raw_status(job.task_id)
        if is_terminal_async_job_status(raw_status):
            return _already_finished_stop_result(job.task_id, raw_status)

    tenant_id = scope.tenant_id
    user_id = scope.user_id
    # Record the Stop before the signal: the intent fences the updates the child already queued, and an update
    # it commits while its run unwinds meets the intent at delivery (``cancel_delivery_from_stopped_sender``).
    stop_intent = await _record_running_child_stop(job, scope)
    if stop_intent is not None:
        stop_id, payload = stop_intent
        schedule_subtree_cancellation(stop_id, payload, tenant_id=tenant_id, user_id=user_id)
    if not await cancel_call(job.task_id, tenant=tenant_id, user_id=user_id):
        # The run's call is not registered here or in Redis (another process
        # with Redis unavailable, or not yet registered). Mirror the UI run-stop
        # path: a task that finished meanwhile is already finished; otherwise
        # leave an owner-scoped stop marker its registration consumes, and
        # cancel the job row, which the run's lease heartbeat reads and halts
        # on. This tool wrote that row itself, so reading it back confirms
        # nothing about the run.
        raw_status = await _current_raw_status(job.task_id)
        if is_terminal_async_job_status(raw_status):
            return _already_finished_stop_result(job.task_id, raw_status)
        # The marker only speeds the stop up (a run that registers later, or a
        # remote poller, reads it); the cancelled row is what halts the run.
        await queue_call_cancellation(job.task_id, tenant=tenant_id, user_id=user_id)
        if not await mark_cancelled(job.task_id, STOP_REASON):
            raw_status = await _current_raw_status(job.task_id)
            if is_terminal_async_job_status(raw_status):
                return _already_finished_stop_result(job.task_id, raw_status)
            raise_task_error(
                "stop_agent",
                CANCELLATION_UNAVAILABLE,
                "The stop could not be delivered; the sub-agent is still running. Tell the user, or call "
                "stop_agent again later in this conversation.",
                task_id=job.task_id,
            )
        _log_stopped(job.task_id, confirmed=False)
        return {
            "task_id": job.task_id,
            "stopped": True,
            "status": "cancellation_requested",
            "confirmed": False,
            "note": f"Stop recorded; the sub-agent halts within {int(ASYNC_JOB_HEARTBEAT_INTERVAL_SECONDS)} "
            "seconds. No completion follow-up will arrive.",
        }

    # The UI's run-stop confirm loop: the stopped run writes the cancelled row.
    for _ in range(STOP_CONFIRM_ATTEMPTS):
        raw_status = await _current_raw_status(job.task_id)
        if raw_status == "cancelled":
            _log_stopped(job.task_id, confirmed=True)
            return {
                "task_id": job.task_id,
                "stopped": True,
                "status": "cancelled",
                "confirmed": True,
                "note": "Sub-agent stopped. No completion follow-up will arrive.",
            }
        if is_terminal_async_job_status(raw_status):
            return _already_finished_stop_result(job.task_id, raw_status)
        await asyncio.sleep(STOP_CONFIRM_POLL_SECONDS)
    _log_stopped(job.task_id, confirmed=False)
    return {
        "task_id": job.task_id,
        "stopped": True,
        "status": "cancellation_requested",
        "confirmed": False,
        "note": "Stop delivered; the sub-agent halts at its next checkpoint, within seconds. "
        "No completion follow-up will arrive.",
    }


async def _record_running_child_stop(
    job: SubAgentJob, scope: RuntimeScope, *, session: AsyncSession | None = None
) -> tuple[str, dict[str, Any]] | None:
    """Commit a running child's Stop intent and fence its queued updates; ``None`` once it is no longer running.

    The intent is an ordinary subtree Stop of the child's own call, so the batch worker settles it like any
    other. The fence spans the whole delegated conversation, so updates from earlier attempts are cancelled
    with the running one's.
    """
    async with tenant_write_scope(session) as session:
        status = await session.scalar(
            sa.select(BatchJob.status)
            .where(BatchJob.id == job.task_id, BatchJob.created_by_user_id == scope.user_id)
            .with_for_update()
        )
        if status != "processing":
            return None
        anchor_call_id = await session.scalar(
            sa.select(BatchJob.job_metadata["config"]["tool_call_id"].astext).where(
                BatchJob.id == job.conversation_task_id, BatchJob.created_by_user_id == scope.user_id
            )
        )
        if anchor_call_id is None:
            raise ValueError("Delegated conversation address is missing")
        await fence_subtree_deliveries_in_session(
            session,
            conversation_id=job.conversation_id,
            parent_call_id=anchor_call_id,
            tenant_id=scope.tenant_id,
            user_id=scope.user_id,
        )
        return await enqueue_subtree_cancellation_job_in_session(
            session,
            tenant_id=scope.tenant_id,
            user_id=scope.user_id,
            conversation_id=job.conversation_id,
            parent_call_id=job.tool_call_id,
        )


def _log_stopped(task_id: str, *, confirmed: bool) -> None:
    logger.info(
        "stop_agent: stop delivered",
        event="stop_agent.stopped",
        data={"task_id": task_id, "confirmed": confirmed},
    )


def _already_finished_stop_result(task_id: str, raw_status: str) -> StopAgentResult:
    status = public_async_job_status(raw_status)
    logger.info(
        f"stop_agent: task already {status}",
        event="stop_agent.already_terminal",
        data={"task_id": task_id, "raw_status": raw_status},
    )
    return {
        "task_id": task_id,
        "stopped": False,
        "status": status,
        "note": f"Sub-agent had already {status}; nothing to stop.",
    }


async def _current_raw_status(task_id: str) -> str:
    job = await get_status(task_id)
    if job is None:
        raise RuntimeError(f"Background task {task_id!r} disappeared while it was being stopped")
    return str(job["status"])
