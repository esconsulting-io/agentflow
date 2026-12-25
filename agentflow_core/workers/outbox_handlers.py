"""Outbox handler registrations for durable background writes.

Three streaming-path handlers cover hot-path execution writes:
``complete_execution_part``, ``record_text_segment`` (writes
``agent_text``), and ``record_reasoning_segment`` (writes
``agent_reasoning``). ``record_llm_usage`` writes one row per LiteLLM call
into ``llm_usage_events``. Artifact goal handlers enqueue deterministic
batch jobs after a durable artifact action has already been recorded; the
question-answer handler does the same after a non-blocking answer commits.

Registering every handler here — at import time — keeps the outbox worker
honest: any row it picks up maps to a known handler, and any call site
that enqueues an unknown name fails loudly.

The streaming-path three delegate to ``ExecutionService`` methods. The
synchronous enqueue is the durability commit, and the background apply
is an optimisation for low happy-path latency.

**Idempotency contract.** ``record_text_segment`` / ``record_reasoning_
segment`` payloads carry a caller-supplied ``part_id`` (generated once at
enqueue time). A handler retry — inline-apply crash, worker re-claim
after SIGKILL — collides on that primary key and raises ``IntegrityError``.
We treat the collision as "already applied" and return successfully so the
outbox DELETE runs; at-least-once delivery stays at-most-once per logical
segment. ``complete_execution_part`` is keyed on the deterministic tool
``part_id`` and deliberately lets the database reserve the terminal response
seq; a queued local seq can be stale by the time the outbox applies.
``record_llm_usage`` carries a writer-generated ``usage_event_key`` and the
table has a partial unique index on ``(tenant_name, usage_event_key)``, so
handler retries are at-most once per logical usage event without coupling the
provider hot path to the tenant database transaction. Missing keys fail loudly
because usage events without idempotency are accounting bugs.
Artifact goal handlers carry deterministic job ids, seed ids, and root ids,
so a retry after a process crash resumes the same logical follow-up instead
of creating a second user-visible action. The outbox worker never runs the
root-agent follow-up inline; the batch worker owns that long-running execution.

**Terminal-violation contract.** A ``ForeignKeyViolationError`` is only
terminal when the ``conversations`` row the payload references is actually
gone (test teardown dropped it, or a crashed stream left orphaned outbox
rows). We confirm absence with a cheap existence probe before dropping the
write; if the conversation still exists the FK error is treated as
retryable so a real write is never silently discarded. Any other
``IntegrityError`` propagates for retry — the worker's exponential backoff
handles transient faults.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
from datetime import datetime
import json
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agents.child_message_wake_jobs import (
    CHILD_MESSAGE_WAKE_OPERATION,
    child_message_wake_request,
    enqueue_child_message_wake_job,
    resolve_child_message_part_id,
)
from agentflow_core.agents.integration_connected_follow_up import enqueue_integration_connected_follow_up
from agentflow_core.agents.question_answer_follow_up import enqueue_question_answer_follow_up_job
from agentflow_core.artifacts.artifact_service import ARTIFACT_WRITE_ACCESS_LEVEL
from agentflow_core.artifacts.follow_up import ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY
from agentflow_core.batch import artifact_follow_up as follow_up
from agentflow_core.batch.background_follow_up_jobs import enqueue_background_follow_up_job
from agentflow_core.batch.subtree_cancellation import enqueue_subtree_cancellation_job_in_session
from agentflow_core.budget.provider_dispatch_attempt import (
    HANDLER_PROVIDER_DISPATCH_ATTEMPT,
    drain_stale_provider_dispatch_attempt,
)
from agentflow_core.conversation_access import conversation_exists
from agentflow_core.conversations import history_rebuilder
from agentflow_core.database._sqlstate import PG_FOREIGN_KEY_VIOLATION, PG_UNIQUE_VIOLATION, constraint_name, sqlstate
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.database.conversation_stream_notifications import notify_conversation_streams_changed
from agentflow_core.database.outbox_contract import (
    HANDLER_ARTIFACT_ACTION_FOLLOW_UP,
    HANDLER_CLEANUP_DELETED_CONVERSATIONS,
    HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION,
    HANDLER_INTEGRATION_CONNECTED_FOLLOW_UP,
    HANDLER_QUESTION_ANSWER_FOLLOW_UP,
    HANDLER_RECORD_LLM_REQUEST_SNAPSHOT,
    HANDLER_RECORD_LLM_USAGE,
    HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP,
    HANDLER_TRIGGER_CHILD_MESSAGE_WAKE,
    TerminalOutboxError,
)
from agentflow_core.execution.model_policy_snapshot import require_runtime_model_policy_overlay
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution.run_callback_delivery import RUN_CALLBACK_HANDLER, deliver_run_callback
from agentflow_core.execution.runtime_budget_snapshot import require_runtime_budget_context
from agentflow_core.execution.runtime_scope_snapshot import require_runtime_scope_snapshot
from agentflow_core.execution_contract import (
    HANDLER_COMPLETE_EXECUTION_PART,
    HANDLER_RECORD_AGENT_REASONING_SEGMENT,
    HANDLER_RECORD_AGENT_TEXT_SEGMENT,
)
from agentflow_core.llm.billing.llm_usage_writer import insert_llm_usage_event_in_session
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.outbox_service import OutboxPostCommit, OutboxRetryPolicy, register_outbox_handler
from agentflow_core.plugins.knowledge_scope import KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY, KnowledgeBaseScopeProjection
from agentflow_core.request_capture import (
    SNAPSHOT_FORMAT_MANIFEST,
    RequestBlobValues,
    provider_request_blob,
    upsert_request_blobs,
)
from agentflow_core.request_snapshots.llm_request_snapshot_service import parse_request_manifest
from agentflow_core.usage_contracts.llm_usage_outbox import LlmUsageOutboxPayload, UnsupportedUsageContract
from agentflow_core.utils.datetime_utils import as_utc_aware
from agentflow_core.utils.validation import require_trimmed_str
from agentflow_core.workers import agent_jobs

logger = get_logger()


async def _conversation_exists(conversation_id: Any) -> bool:
    """Cheap existence probe for the payload's conversation row.

    Runs in a fresh session because the IntegrityError that triggered this
    check has already aborted the in-flight transaction.
    """
    if not isinstance(conversation_id, str) or not conversation_id:
        return False
    return await conversation_exists(conversation_id)


async def _absorb_integrity_error(exc: IntegrityError, handler: str, payload: dict[str, Any]) -> bool:
    """Classify an IntegrityError and decide whether to swallow it.

    Returns True if the caller should treat the error as terminal-success
    (outbox DELETE runs, no retry). Returns False if the caller should
    re-raise so the worker retries with backoff.
    """
    code = sqlstate(exc)
    if code == PG_UNIQUE_VIOLATION:
        if constraint_name(exc) == "conversation_parts_pkey":
            # PK collision on caller-supplied part_id — a prior apply already
            # committed this row. Idempotent success.
            logger.debug(f"{handler} idempotent no-op (part_id={payload.get('part_id')!r})")
            return True
        return False
    if code == PG_FOREIGN_KEY_VIOLATION:
        # An FK violation is only terminal when the referenced conversation is
        # actually gone (test teardown, crashed-stream orphan). A different FK
        # — or a transient visibility gap — must NOT discard the write, so
        # confirm absence before dropping; otherwise retry.
        conversation_id = payload.get("conversation_id")
        if await _conversation_exists(conversation_id):
            logger.warning(
                f"{handler} FK violation but conversation {conversation_id!r} exists; "
                f"retrying (part_id={payload.get('part_id')!r})",
                event="outbox.fk_violation.retrying",
            )
            return False
        logger.warning(
            f"{handler} dropped: referenced conversation "
            f"{conversation_id!r} no longer exists "
            f"(part_id={payload.get('part_id')!r})",
            event="outbox.conversation_missing.dropped",
        )
        return True
    return False


async def _cleanup_deleted_conversations(
    payload: dict[str, Any],
    *,
    session: AsyncSession,  # noqa: ARG001 - outbox handler signature; the cascade already removed the cache rows
) -> OutboxPostCommit:

    ids = payload["conversation_ids"]
    if not isinstance(ids, list) or not ids or any(not isinstance(value, str) or not value for value in ids):
        raise ValueError("conversation_ids must be a non-empty list of conversation identifiers")
    if get_current_tenant() is None:
        raise RuntimeError("Deleted conversation cleanup requires the worker's tenant database scope")
    # cached_results rows already went with their conversations (FK ON DELETE CASCADE, CQ-096);
    # what is left outside the database is the history caches.
    for conversation_id in ids:
        await history_rebuilder.invalidate_history_caches(conversation_id)

    async def notify() -> None:
        await notify_conversation_streams_changed(ids)

    return OutboxPostCommit(callback=notify, description="deleted_conversations.notify")


async def _wake_conversation_readers(conversation_id: str) -> None:
    """Wake readers of a committed part. A failed wake only costs them their own timed re-read."""
    try:
        await notify_conversation_streams_changed([conversation_id])
    except Exception as exc:  # noqa: BLE001 - the part is already committed; the wake is a hint.
        logger.warning(
            "Conversation wake failed after an outbox write",
            event="outbox.conversation_wake.failed",
            data={"conversation_id": conversation_id, "error_type": type(exc).__name__},
            exc_info=True,
        )


def _wake_after_commit(conversation_id: str) -> OutboxPostCommit:
    """The part was written in the outbox's transaction, so the part store left the wake to the outbox."""

    async def wake() -> None:
        await _wake_conversation_readers(conversation_id)

    return OutboxPostCommit(callback=wake, description="conversation_part.wake")


def _outbox_parse_iso(value: Any, field_name: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Outbox {field_name} must be an ISO datetime string")
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"Outbox {field_name} must be an ISO datetime string") from exc


def _outbox_aware_datetime(value: Any, field_name: str) -> datetime | None:
    """Parse an ISO string for a ``timestamptz`` column.

    Aware UTC at every timestamptz boundary: asyncpg encodes a naive datetime
    bound to a timestamptz column using the client's local timezone, which
    stores the wrong instant on any non-UTC host.
    """
    parsed = _outbox_parse_iso(value, field_name)
    return as_utc_aware(parsed) if parsed is not None else None


def _outbox_json_object(value: Any, field_name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"Outbox {field_name} must be a JSON object")
    return value


async def _validate_artifact_action_user(
    *, conversation_id: str, user_id: str, artifact_action_part_id: str, session: AsyncSession
) -> None:
    db = await get_database()
    has_access = await ConversationGrantStore(db).verify_conversation_access(
        conversation_id,
        user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
        session=session,
    )
    if not has_access:
        raise PermissionError("Artifact action user cannot access the conversation")

    artifact_action_part = await ConversationPartReadStore(db).get_conversation_part(
        artifact_action_part_id, session=session
    )
    if artifact_action_part is None:
        raise ValueError("Artifact action context part was not found")
    if artifact_action_part.conversation_id != conversation_id:
        raise ValueError("Artifact action context part does not belong to the conversation")
    if artifact_action_part.part_type != "system_event":
        raise ValueError("Artifact action context part must be a system event")
    if artifact_action_part.extra_metadata.get("trigger_type") != "artifact_action":
        raise ValueError("Artifact action context part must be an artifact action")


async def _complete_execution_part(payload: dict[str, Any], *, session: Any | None = None) -> OutboxPostCommit | None:
    extra_metadata = None
    if payload.get("extra_metadata") is not None:
        extra_metadata = _outbox_json_object(payload["extra_metadata"], "extra_metadata")
    cleanup = None
    if payload.get("descendant_cancellation") is not None:
        if session is None:
            raise RuntimeError("Descendant cancellation must commit with its parent's terminal row")
        if payload["status"] not in {"failed", "cancelled"}:
            raise ValueError("Only an unsuccessful sub-agent cancels its descendants")
        cleanup = _outbox_json_object(payload["descendant_cancellation"], "descendant_cancellation")
    completed = await ExecutionService.complete_execution_part(
        part_id=payload["part_id"],
        output_data=payload.get("output_data"),
        error_info=payload.get("error_info"),
        status=payload.get("status", "completed"),
        extra_metadata=extra_metadata,
        # Stamped by the producer when the work finished, not by this worker
        # when the row is applied — the gap between the two is outbox lag and
        # does not belong in the execution's duration.
        completed_at=_outbox_aware_datetime(payload.get("completed_at"), "completed_at"),
        session=session,
    )
    if cleanup is None:
        return _wake_after_commit(completed.conversation_id) if completed is not None else None

    tenant_id = require_trimmed_str(get_current_tenant(), "tenant_id")
    user_id = require_trimmed_str(cleanup.get("user_id"), "user_id")
    job_id, request_payload = await enqueue_subtree_cancellation_job_in_session(
        session,
        tenant_id=tenant_id,
        user_id=user_id,
        conversation_id=require_trimmed_str(cleanup.get("conversation_id"), "conversation_id"),
        parent_call_id=require_trimmed_str(cleanup.get("parent_call_id"), "parent_call_id"),
    )

    async def _dispatch() -> None:
        if completed is not None:
            await _wake_conversation_readers(completed.conversation_id)
        await agent_jobs.process_async_job(
            job_id, request_payload=request_payload, tenant_id=tenant_id, user_id=user_id
        )

    return OutboxPostCommit(callback=_dispatch, description="subtree_cancellation.dispatch")


async def _record_agent_text_segment(payload: dict[str, Any], *, session: Any | None = None) -> OutboxPostCommit | None:
    # Empty answer segments are invalid; an explicit cancellation marker is a
    # durable timeline state even when it has no visible text.
    if not payload.get("content") and not (
        payload.get("content") == ""
        and payload.get("status") == "cancelled"
        and isinstance(payload.get("extra_metadata"), dict)
        and payload["extra_metadata"].get("cancelled") is True
    ):
        return None
    try:
        await ExecutionService.record_agent_text_segment(
            conversation_id=payload["conversation_id"],
            call_id=payload["call_id"],
            parent_call_id=payload.get("parent_call_id"),
            root_call_id=payload.get("root_call_id"),
            content=payload["content"],
            seq=payload["seq"],
            extra_metadata=_outbox_json_object(payload.get("extra_metadata"), "extra_metadata"),
            part_id=payload.get("part_id"),
            status=payload.get("status"),
            started_at=_outbox_aware_datetime(payload.get("started_at"), "started_at"),
            completed_at=_outbox_aware_datetime(payload.get("completed_at"), "completed_at"),
            session=session,
        )
    except IntegrityError as exc:
        if not await _absorb_integrity_error(exc, "record_agent_text_segment", payload):
            raise
        return None
    return _wake_after_commit(payload["conversation_id"])


async def _record_agent_reasoning_segment(
    payload: dict[str, Any], *, session: Any | None = None
) -> OutboxPostCommit | None:
    # Reasoning segments are first-class transcript parts. The original helper
    # lived on ``Agent`` and mirrored ``record_agent_text_segment`` one-to-one after
    # computing the seq fallback — replicate that resolution here so the outbox
    # payload remains stable.
    if not payload.get("content"):
        return None
    seq = payload.get("seq")
    if seq is None:
        fallback = payload.get("fallback_content_seq")
        seq = max(fallback - 1, 0) if isinstance(fallback, int) else 0
    extra_metadata = dict(_outbox_json_object(payload.get("extra_metadata"), "extra_metadata"))
    extra_metadata.setdefault("show_in_timeline", bool(payload.get("parent_call_id")))
    try:
        await ExecutionService.record_agent_reasoning_segment(
            conversation_id=payload["conversation_id"],
            call_id=payload["call_id"],
            parent_call_id=payload.get("parent_call_id"),
            root_call_id=payload.get("root_call_id"),
            content=payload["content"],
            seq=seq,
            extra_metadata=extra_metadata,
            part_id=payload.get("part_id"),
            started_at=_outbox_aware_datetime(payload.get("started_at"), "started_at"),
            completed_at=_outbox_aware_datetime(payload.get("completed_at"), "completed_at"),
            session=session,
        )
    except IntegrityError as exc:
        if not await _absorb_integrity_error(exc, "record_agent_reasoning_segment", payload):
            raise
        return None
    return _wake_after_commit(payload["conversation_id"])


async def _record_llm_usage(payload: dict[str, Any], *, session: Any | None = None) -> OutboxPostCommit | None:
    """Insert one row into ``llm_usage_events`` for the current tenant.

    The producer and this handler decode through ``LlmUsageOutboxPayload``;
    the handler only owns the SQL/session adapter. It uses the caller's outbox
    transaction when one is supplied, otherwise opens a per-tenant session via
    ``get_database()`` and issues a thin raw SQL INSERT.

    Design choices:
    - No ORM model. The table is append-only, the writer must be cheap, and
      adding a model would only serve querying (admin UI, PR 4). Keep hot
      path overhead minimal by generating SQL directly.
    - Malformed accounting payloads fail before SQL execution so the durable
      outbox retry policy remains authoritative.
    - JSON objects are encoded as text and cast to jsonb at the DB boundary,
      matching ``persistence_outbox.payload`` in ``outbox_service.py``.
    """
    try:
        usage_event = LlmUsageOutboxPayload.decode(payload)
    except UnsupportedUsageContract as exc:
        raise TerminalOutboxError(str(exc)) from exc
    if get_current_tenant() != usage_event.tenant_name:
        raise ValueError("LLM usage payload tenant must match the active worker tenant")

    if session is not None:
        await insert_llm_usage_event_in_session(session, usage_event)
    else:
        db = await get_database()
        async with db.async_session_factory() as db_session:
            await insert_llm_usage_event_in_session(db_session, usage_event)
            await db_session.commit()

    params = usage_event.sql_bind_projection()

    logger.debug(
        f"Recorded llm_usage_events row for {params['provider']}/{params['model_name']}",
        event="llm_usage.recorded",
        data={
            "tenant_name": params["tenant_name"],
            "principal_type": params["principal_type"],
            "model_name": params["model_name"],
            "total_cost_usd": params["total_cost_usd"],
            "success": params["success"],
        },
    )


_LLM_REQUEST_SNAPSHOT_REQUIRED_FIELDS: tuple[str, ...] = (
    "usage_event_key",
    "system_hash",
    "messages_hash",
    "system_blob_b64",
    "system_byte_size",
)
_MANIFEST_SNAPSHOT_REQUIRED_FIELDS: tuple[str, ...] = (
    "usage_event_key",
    "system_hash",
    "messages_hash",
    "blob_hashes",
    "request_manifest",
    "params",
)
_SNAPSHOT_COLUMNS: tuple[str, ...] = (
    "usage_event_key",
    "call_id",
    "system_hash",
    "tools_hash",
    "messages_hash",
    "provider_request_hash",
    "blob_hashes",
    "request_manifest",
    "capture_reason",
    "history_scope",
    "params",
)


def _missing_llm_request_snapshot_fields(payload: dict[str, Any], fields: tuple[str, ...]) -> list[str]:
    return [field for field in fields if field not in payload or payload[field] is None or payload[field] == ""]


def _request_blob_values(*, blob_hash_hex: str, blob_b64: str, byte_size: Any) -> RequestBlobValues:
    if type(byte_size) is not int or byte_size < 0:
        raise ValueError(f"record_llm_request_snapshot blob byte_size must be a non-negative int, got {byte_size!r}")
    return {"hash": bytes.fromhex(blob_hash_hex), "content": base64.b64decode(blob_b64), "byte_size": byte_size}


def _snapshot_hash(value: Any, field_name: str) -> bytes:
    if not isinstance(value, str) or len(value) != 64:
        raise ValueError(f"record_llm_request_snapshot {field_name} must be a SHA-256 hex digest")
    return bytes.fromhex(value)


def _snapshot_history_scope(payload: dict[str, Any]) -> str | None:
    history_scope = payload.get("history_scope")
    if history_scope is not None and history_scope not in {"conversation", "delegated"}:
        raise ValueError(f"record_llm_request_snapshot history_scope has invalid value {history_scope!r}")
    return history_scope


async def _insert_snapshot_row(session: Any, values: dict[str, Any], created_at: datetime | None) -> None:
    """Write one ``llm_request_snapshots`` row; a retry of an applied row is a no-op."""
    columns = list(_SNAPSHOT_COLUMNS)
    if created_at is not None:
        values = {**values, "created_at": created_at}
        columns.append("created_at")
    casts = {"params": "CAST(:params AS jsonb)", "request_manifest": "CAST(:request_manifest AS jsonb)"}
    values_sql = ", ".join(casts.get(column, f":{column}") for column in columns)
    await session.execute(
        sa.text(
            f"INSERT INTO llm_request_snapshots ({', '.join(columns)}) VALUES ({values_sql}) "  # noqa: S608  # QRY-5[literal-fragment]: columns is the fixed literal list above; values bound
            "ON CONFLICT (usage_event_key) DO NOTHING"
        ).bindparams(sa.bindparam("blob_hashes", type_=postgresql.ARRAY(postgresql.BYTEA))),
        values,
    )


async def _whole_blob_snapshot_write(payload: dict[str, Any]) -> Callable[[Any], Awaitable[None]]:
    """Validate a payload carrying whole compressed blobs and return the write that applies it.

    Captures enqueue these while ``LLM_REQUEST_SNAPSHOT_MANIFEST_WRITES_ENABLED`` is off. Required fields raise
    ``KeyError`` on absence (no silent defaults for data we need); older payloads may omit the message blob because
    the exact-message field was added after the handler shipped. ``tools_hash`` is NULL-able — calls without tools
    omit it.
    """
    missing = _missing_llm_request_snapshot_fields(payload, _LLM_REQUEST_SNAPSHOT_REQUIRED_FIELDS)
    if missing:
        raise KeyError(f"record_llm_request_snapshot payload missing required fields: {sorted(missing)}")

    params = _outbox_json_object(payload.get("params"), "params")
    created_at = _outbox_aware_datetime(payload.get("created_at"), "created_at")
    tools_hash_hex = payload.get("tools_hash")
    message_blob_fields = ("messages_blob_b64", "messages_byte_size")
    has_message_blob = any(field in payload for field in message_blob_fields)
    if has_message_blob:
        missing_message_blob = _missing_llm_request_snapshot_fields(payload, message_blob_fields)
        if missing_message_blob:
            raise KeyError(
                "record_llm_request_snapshot payload missing required message fields: "
                + str(sorted(missing_message_blob))
            )
    history_scope = _snapshot_history_scope(payload)

    blob_kinds = ["system"]
    if has_message_blob:
        blob_kinds.append("messages")
    if tools_hash_hex is not None:
        if not tools_hash_hex:
            raise KeyError("record_llm_request_snapshot payload has blank tools_hash")
        missing_tools = _missing_llm_request_snapshot_fields(payload, ("tools_blob_b64", "tools_byte_size"))
        if missing_tools:
            raise KeyError(f"record_llm_request_snapshot payload missing required tool fields: {sorted(missing_tools)}")
        blob_kinds.append("tools")
    blobs = [
        _request_blob_values(
            blob_hash_hex=payload[f"{kind}_hash"],
            blob_b64=payload[f"{kind}_blob_b64"],
            byte_size=payload[f"{kind}_byte_size"],
        )
        for kind in blob_kinds
    ]

    provider_hash = None
    if params.get("provider_request") is not None:
        params = params.copy()
        provider_blob = await asyncio.to_thread(provider_request_blob, params.pop("provider_request"))
        blobs.append(provider_blob)
        provider_hash = provider_blob["hash"]

    values = {
        "usage_event_key": payload["usage_event_key"],
        "call_id": payload.get("call_id"),
        "system_hash": bytes.fromhex(payload["system_hash"]),
        "tools_hash": bytes.fromhex(tools_hash_hex) if tools_hash_hex is not None else None,
        "messages_hash": bytes.fromhex(payload["messages_hash"]),
        "provider_request_hash": provider_hash,
        "blob_hashes": None,
        "request_manifest": None,
        # The capture-time HistoryRebuilder verdict is carried in the payload as an explicit reason. NULL means the
        # payload predates the column, which reads back as no capture-time proof.
        "capture_reason": payload.get("capture_reason"),
        "history_scope": history_scope,
        "params": json.dumps(params),
    }

    async def write(active_session: Any) -> None:
        await upsert_request_blobs(active_session, blobs)
        await _insert_snapshot_row(active_session, values, created_at)

    return write


_LOCK_REFERENCED_BLOBS = sa.text(
    "SELECT hash FROM llm_request_blobs WHERE hash = ANY(:hashes) ORDER BY hash FOR KEY SHARE"
).bindparams(sa.bindparam("hashes", type_=postgresql.ARRAY(postgresql.BYTEA)))


async def _manifest_snapshot_write(payload: dict[str, Any]) -> Callable[[Any], Awaitable[None]]:
    """Validate a manifest payload and return the write that applies it.

    The capture committed every blob the manifest references in the same transaction as this outbox row, or found
    it committed earlier and refreshed; a referenced blob that is absent is a broken invariant, not a transient
    fault, so the row is parked for an operator instead of writing a snapshot that cannot be read.
    """
    missing = _missing_llm_request_snapshot_fields(payload, _MANIFEST_SNAPSHOT_REQUIRED_FIELDS)
    if missing:
        raise KeyError(f"record_llm_request_snapshot payload missing required fields: {sorted(missing)}")
    usage_event_key = require_trimmed_str(payload["usage_event_key"], "usage_event_key")
    params = _outbox_json_object(payload["params"], "params")
    if "provider_request" in params:
        raise ValueError("record_llm_request_snapshot manifest params must not carry the provider request")
    created_at = _outbox_aware_datetime(payload.get("created_at"), "created_at")
    history_scope = _snapshot_history_scope(payload)
    system_hash = _snapshot_hash(payload["system_hash"], "system_hash")
    tools_hash = _snapshot_hash(payload["tools_hash"], "tools_hash") if payload.get("tools_hash") is not None else None
    messages_hash = _snapshot_hash(payload["messages_hash"], "messages_hash")
    if not isinstance(payload["blob_hashes"], list):
        raise ValueError("record_llm_request_snapshot blob_hashes must be a list")
    blob_hashes = [_snapshot_hash(value, "blob_hashes") for value in payload["blob_hashes"]]
    if len(set(blob_hashes)) != len(blob_hashes):
        raise ValueError("record_llm_request_snapshot blob_hashes must be distinct")
    parse_request_manifest(payload["request_manifest"], blob_count=len(blob_hashes))
    referenced = {system_hash, *blob_hashes} | ({tools_hash} if tools_hash is not None else set())
    values = {
        "usage_event_key": usage_event_key,
        "call_id": payload.get("call_id"),
        "system_hash": system_hash,
        "tools_hash": tools_hash,
        "messages_hash": messages_hash,
        "provider_request_hash": None,
        "blob_hashes": blob_hashes,
        "request_manifest": json.dumps(payload["request_manifest"]),
        "capture_reason": payload.get("capture_reason"),
        "history_scope": history_scope,
        "params": json.dumps(params),
    }

    async def write(active_session: Any) -> None:
        # Key-share locks hold off the orphan sweep from the check until the row that references the blobs commits.
        present = (await active_session.execute(_LOCK_REFERENCED_BLOBS, {"hashes": sorted(referenced)})).scalars().all()
        if len(present) != len(referenced):
            raise TerminalOutboxError(
                f"Request snapshot {usage_event_key} references {len(referenced) - len(present)} missing blob(s)"
            )
        await _insert_snapshot_row(active_session, values, created_at)

    return write


async def _record_llm_request_snapshot(payload: dict[str, Any], *, session: Any | None = None) -> None:
    """Write one ``llm_request_snapshots`` row from a capture's outbox payload.

    Two payload formats are applied, both enqueued by ``framework.request_capture``, which
    selects one per capture by ``LLM_REQUEST_SNAPSHOT_MANIFEST_WRITES_ENABLED``. A manifest payload
    (``snapshot_format`` 2) references blobs its capture already committed; this handler share-locks them, checks
    they are all stored and inserts the row. A payload without ``snapshot_format`` carries whole compressed blobs,
    which this handler stores with the row. The snapshot row is idempotent via
    ``ON CONFLICT (usage_event_key) DO NOTHING`` so a handler retry collapses to a no-op.
    """
    if "snapshot_format" in payload:
        if payload["snapshot_format"] != SNAPSHOT_FORMAT_MANIFEST:
            raise ValueError(f"Unsupported request snapshot format {payload['snapshot_format']!r}")
        write = await _manifest_snapshot_write(payload)
    else:
        write = await _whole_blob_snapshot_write(payload)

    if session is not None:
        await write(session)
    else:
        db = await get_database()
        async with db.async_session_factory() as own_session:
            await write(own_session)
            await own_session.commit()


async def _artifact_action_follow_up(payload: dict[str, Any], *, session: AsyncSession) -> None:

    user_id = require_trimmed_str(payload.get("user_id"), "user_id")
    summary = payload.get("summary")
    if not isinstance(summary, dict):
        raise ValueError("Outbox summary must be a JSON object")
    raw_knowledge_base_scope = payload.get(KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY)
    knowledge_base_scope = (
        KnowledgeBaseScopeProjection.from_payload(raw_knowledge_base_scope)
        if raw_knowledge_base_scope is not None
        else None
    )

    conversation_id = require_trimmed_str(payload.get("conversation_id"), "conversation_id")
    artifact_action_part_id = require_trimmed_str(
        payload.get(ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY), ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY
    )
    await _validate_artifact_action_user(
        conversation_id=conversation_id,
        user_id=user_id,
        artifact_action_part_id=artifact_action_part_id,
        session=session,
    )
    await follow_up.enqueue_artifact_action_follow_up_job(
        conversation_id=conversation_id,
        user_id=user_id,
        artifact_id=require_trimmed_str(payload.get("artifact_id"), "artifact_id"),
        artifact_type=require_trimmed_str(payload.get("artifact_type"), "artifact_type"),
        label=require_trimmed_str(payload.get("label"), "label"),
        action_name=require_trimmed_str(payload.get("action_name"), "action_name"),
        event_id=require_trimmed_str(payload.get("event_id"), "event_id"),
        artifact_action_part_id=artifact_action_part_id,
        summary=summary,
        seed_part_id=require_trimmed_str(payload.get("seed_part_id"), "seed_part_id"),
        knowledge_base_scope=knowledge_base_scope,
        model_policy_overlay=require_runtime_model_policy_overlay(payload, owner="artifact-action follow-up outbox"),
        runtime_scope_snapshot=require_runtime_scope_snapshot(payload, owner="artifact-action follow-up outbox"),
        budget_context=require_runtime_budget_context(payload, owner="artifact-action follow-up outbox"),
        session=session,
    )


async def _goal_progress_after_artifact_action(payload: dict[str, Any], *, session: AsyncSession) -> None:

    user_id = require_trimmed_str(payload.get("user_id"), "user_id")
    conversation_id = require_trimmed_str(payload.get("conversation_id"), "conversation_id")
    artifact_action_part_id = require_trimmed_str(
        payload.get(ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY), ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY
    )
    raw_knowledge_base_scope = payload.get(KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY)
    knowledge_base_scope = (
        KnowledgeBaseScopeProjection.from_payload(raw_knowledge_base_scope)
        if raw_knowledge_base_scope is not None
        else None
    )
    await _validate_artifact_action_user(
        conversation_id=conversation_id,
        user_id=user_id,
        artifact_action_part_id=artifact_action_part_id,
        session=session,
    )
    await follow_up.enqueue_goal_progress_after_artifact_action_job(
        conversation_id=conversation_id,
        user_id=user_id,
        artifact_action_part_id=artifact_action_part_id,
        knowledge_base_scope=knowledge_base_scope,
        model_policy_overlay=require_runtime_model_policy_overlay(payload, owner="goal-progress follow-up outbox"),
        runtime_scope_snapshot=require_runtime_scope_snapshot(payload, owner="goal-progress follow-up outbox"),
        budget_context=require_runtime_budget_context(payload, owner="goal-progress follow-up outbox"),
        session=session,
    )


async def _integration_connected_follow_up(payload: dict[str, Any], *, session: AsyncSession) -> None:
    await enqueue_integration_connected_follow_up(payload, session=session)


async def _question_answer_follow_up(payload: dict[str, Any], *, session: AsyncSession) -> None:
    await enqueue_question_answer_follow_up_job(
        conversation_id=require_trimmed_str(payload.get("conversation_id"), "conversation_id"),
        user_id=require_trimmed_str(payload.get("user_id"), "user_id"),
        request_id=require_trimmed_str(payload.get("request_id"), "request_id"),
        model_policy_overlay=require_runtime_model_policy_overlay(payload, owner="question-answer follow-up outbox"),
        runtime_scope_snapshot=require_runtime_scope_snapshot(payload, owner="question-answer follow-up outbox"),
        budget_context=require_runtime_budget_context(payload, owner="question-answer follow-up outbox"),
        session=session,
    )


async def _trigger_background_follow_up(payload: dict[str, Any], *, session: Any) -> OutboxPostCommit:
    tenant_id = require_trimmed_str(get_current_tenant(), "tenant_id")
    try:
        job_id, request_payload = await enqueue_background_follow_up_job(
            session=session,
            payload=payload,
        )
    except (ValueError, TypeError, KeyError) as exc:
        raise TerminalOutboxError(f"Invalid background completion: {exc}") from exc

    async def _dispatch() -> None:

        await agent_jobs.process_async_job(job_id, request_payload=request_payload, tenant_id=tenant_id, user_id=None)

    return OutboxPostCommit(callback=_dispatch, description="background_completion_follow_up.dispatch")


async def _trigger_child_message_wake(payload: dict[str, Any], *, session: Any) -> OutboxPostCommit:
    tenant_id = require_trimmed_str(get_current_tenant(), "tenant_id")
    user_id = require_trimmed_str(payload.get("user_id"), "user_id")
    model_policy_overlay = require_runtime_model_policy_overlay(payload, owner="child-message wake outbox")
    budget_context = require_runtime_budget_context(payload, owner="child-message wake outbox")
    # The saved message part is the wake's only content source; intents persisted before
    # part ids carry its (child call, seq) instead.
    request = child_message_wake_request(
        conversation_id=payload.get("conversation_id"),
        child_job_id=payload.get("job_id"),
        message_part_id=await resolve_child_message_part_id(payload, session=session),
        knowledge_base_scope=payload.get(KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY),
    )
    wake_job_id = await enqueue_child_message_wake_job(
        session,
        user_id=user_id,
        request=request,
        model_policy_overlay=model_policy_overlay,
        runtime_scope_snapshot=require_runtime_scope_snapshot(payload, owner="child-message wake outbox"),
        budget_context=budget_context,
    )
    request_payload = {
        "operation": CHILD_MESSAGE_WAKE_OPERATION,
        **request,
        "model_policy_overlay": (model_policy_overlay.to_payload() if model_policy_overlay is not None else None),
        "runtime_scope_snapshot": payload["runtime_scope_snapshot"],
        "budget_context": budget_context.model_dump(mode="json", by_alias=True),
    }

    async def _dispatch() -> None:

        await agent_jobs.process_async_job(
            wake_job_id,
            request_payload=request_payload,
            tenant_id=tenant_id,
            user_id=user_id,
        )

    # The label ends up in ``fire_and_forget``'s failure log line, which is a
    # log-aggregation grouping key. Interpolating ``wake_job_id`` gave every
    # dispatch its own label, so identical failures never grouped. Every other
    # label in the codebase names the operation, not the row.
    return OutboxPostCommit(callback=_dispatch, description="child_message_wake.dispatch")


def register_default_outbox_handlers() -> None:
    """Register every handler the outbox worker expects at runtime.

    Idempotent via ``register_outbox_handler``'s same-function short-circuit,
    so call this at both import time and in test fixtures without fear.
    """
    register_outbox_handler(
        HANDLER_CLEANUP_DELETED_CONVERSATIONS, _cleanup_deleted_conversations, retry_policy=OutboxRetryPolicy(12, True)
    )
    register_outbox_handler(
        HANDLER_COMPLETE_EXECUTION_PART, _complete_execution_part, retry_policy=OutboxRetryPolicy(12, True)
    )
    register_outbox_handler(
        HANDLER_RECORD_AGENT_TEXT_SEGMENT, _record_agent_text_segment, retry_policy=OutboxRetryPolicy(12, True)
    )
    register_outbox_handler(
        HANDLER_RECORD_AGENT_REASONING_SEGMENT,
        _record_agent_reasoning_segment,
        retry_policy=OutboxRetryPolicy(12, True),
    )
    register_outbox_handler(HANDLER_RECORD_LLM_USAGE, _record_llm_usage, retry_policy=OutboxRetryPolicy(64, False))
    register_outbox_handler(
        HANDLER_PROVIDER_DISPATCH_ATTEMPT,
        drain_stale_provider_dispatch_attempt,
        retry_policy=OutboxRetryPolicy(64, False),
    )
    register_outbox_handler(
        HANDLER_RECORD_LLM_REQUEST_SNAPSHOT, _record_llm_request_snapshot, retry_policy=OutboxRetryPolicy(12, True)
    )
    register_outbox_handler(
        HANDLER_ARTIFACT_ACTION_FOLLOW_UP, _artifact_action_follow_up, retry_policy=OutboxRetryPolicy(8, True)
    )
    register_outbox_handler(
        HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION,
        _goal_progress_after_artifact_action,
        retry_policy=OutboxRetryPolicy(8, True),
    )
    register_outbox_handler(
        HANDLER_INTEGRATION_CONNECTED_FOLLOW_UP,
        _integration_connected_follow_up,
        retry_policy=OutboxRetryPolicy(8, True),
    )
    register_outbox_handler(
        HANDLER_QUESTION_ANSWER_FOLLOW_UP, _question_answer_follow_up, retry_policy=OutboxRetryPolicy(8, True)
    )
    register_outbox_handler(
        HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, _trigger_background_follow_up, retry_policy=OutboxRetryPolicy(8, True)
    )
    register_outbox_handler(
        HANDLER_TRIGGER_CHILD_MESSAGE_WAKE, _trigger_child_message_wake, retry_policy=OutboxRetryPolicy(8, True)
    )
    # A drain-only replica must register the callback even if it never enqueues a run.
    register_outbox_handler(RUN_CALLBACK_HANDLER, deliver_run_callback, retry_policy=OutboxRetryPolicy(12, True))


# Register at import time so any module that imports
# ``framework.workers.outbox_handlers`` wires the handlers before any
# enqueue call can run. Producers import handler names from
# ``outbox_contract`` instead, so the API entry point (``app.asgi``) and
# the outbox worker import this module explicitly.
register_default_outbox_handlers()


__all__ = ["register_default_outbox_handlers"]
