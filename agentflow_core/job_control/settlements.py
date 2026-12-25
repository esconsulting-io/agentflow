"""Verify terminal and recovered job results before completing their exact conversation parts."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
import json
from typing import TYPE_CHECKING, Any, Literal

import sqlalchemy as sa

from agentflow_core.config.settings import ASYNC_STALE_RECOVERY_MAX_ATTEMPTS
from agentflow_core.database.connection import resolved_tenant_name
from agentflow_core.database.job_control.job_identity import (
    SUB_AGENT_ASYNC_JOB_ID_PREFIX,
    TOOL_ASYNC_JOB_ID_PREFIX,
    async_job_id,
)
from agentflow_core.database.job_control.job_recovery import (
    STALE_ASYNC_RECOVERY_EXHAUSTED_ERROR,
    _classify_stale_async_items,
    _recovered_background_result,
)
from agentflow_core.database.response_write_fences import _identity, _lost, fence_part_writer_in_session
from agentflow_core.execution_contract import (
    HANDLER_COMPLETE_EXECUTION_PART,
    TERMINAL_OUTCOME_USER_STOPPED,
    build_execution_part_id,
    build_execution_response_part_id,
)
from agentflow_core.job_control.background_result import background_result_extra_metadata, background_result_output_data
from agentflow_core.utils.canonical_json import canonical_json_bytes
from agentflow_core.utils.datetime_utils import as_utc_aware
from agentflow_core.utils.validation import is_exact_str

if TYPE_CHECKING:
    pass

_RECLAIMED_NESTED_REQUEST_ERROR = {
    "error_type": "ExecutionInterrupted",
    "message": "Tool execution interrupted when its owning worker lease expired.",
}
_RECLAIMED_NESTED_REQUEST_METADATA = {"completed_at_source": "stale_recovery_sweep"}
_RECLAIMED_SUB_AGENT_OWNER_REQUESTS_SQL = """
        SELECT scopes.job_id
        FROM unnest(
            CAST(:job_ids AS VARCHAR(255)[]),
            CAST(:conversation_ids AS VARCHAR(255)[]),
            CAST(:owner_request_ids AS VARCHAR(255)[]),
            CAST(:call_ids AS VARCHAR(255)[]),
            CAST(:parent_call_ids AS VARCHAR(255)[]),
            CAST(:root_call_ids AS VARCHAR(255)[]),
            CAST(:tool_names AS VARCHAR(255)[])
        ) AS scopes(job_id, conversation_id, owner_request_id, call_id, parent_call_id, root_call_id, tool_name)
        JOIN conversation_parts AS owner
          ON owner.id = scopes.owner_request_id
         AND owner.conversation_id = scopes.conversation_id
         AND owner.call_id = scopes.call_id
         AND owner.parent_call_id IS NOT DISTINCT FROM scopes.parent_call_id
         AND owner.root_call_id IS NOT DISTINCT FROM scopes.root_call_id
         AND owner.tool_name = scopes.tool_name
        WHERE owner.part_type = 'sub_agent_request' AND owner.status = 'queued'
        ORDER BY owner.conversation_id, owner.seq, owner.id
        FOR UPDATE OF owner
        """
_RECLAIMED_SUB_AGENT_NESTED_REQUESTS_SQL = """
            SELECT scopes.job_id, scopes.parent_call_id, scopes.root_call_id,
                   p.id, p.conversation_id, p.call_id, p.tool_name
            FROM unnest(
                CAST(:job_ids AS VARCHAR(255)[]),
                CAST(:conversation_ids AS VARCHAR(255)[]),
                CAST(:parent_call_ids AS VARCHAR(255)[]),
                CAST(:root_call_ids AS VARCHAR(255)[])
            ) AS scopes(job_id, conversation_id, parent_call_id, root_call_id)
            JOIN conversation_parts AS p
              ON p.conversation_id = scopes.conversation_id
             AND p.parent_call_id = scopes.parent_call_id
             AND p.root_call_id IS NOT DISTINCT FROM scopes.root_call_id
            WHERE p.part_type = 'tool_request'
              AND p.status = 'running'
              AND p.replaced_at IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM conversation_parts AS response
                  WHERE response.id = p.id || '__response'
                    AND response.status IN ('completed', 'failed', 'cancelled')
              )
              AND NOT EXISTS (
                  SELECT 1 FROM persistence_outbox AS completion
                  WHERE completion.handler = :completion_handler
                    AND completion.payload->'intent'->>'part_id' = p.id
                    AND (
                        completion.payload->'intent'->>'conversation_id' IS NULL
                        OR completion.payload->'intent'->>'conversation_id' = p.conversation_id
                    )
              )
              AND NOT EXISTS (
                  SELECT 1 FROM batch_jobs AS independent
                  WHERE independent.operation = 'tool_async'
                    AND independent.metadata->'config'->>'conversation_id' = p.conversation_id
                    AND independent.metadata->'config'->>'tool_call_id' = p.call_id
              )
            ORDER BY p.conversation_id, p.seq, p.id
            FOR UPDATE OF p
            """


@dataclass(frozen=True, slots=True)
class _TerminalJobSource:
    session: Any
    transaction: Any
    tenant_name: str | None
    job_id: str
    owner_id: str | None
    metadata_json: bytes
    abandonment_reason: Literal["cancelled", "lease_expired", "stale_recovery_exhausted"]
    status: str
    completed_at: datetime
    response_json: bytes


@dataclass(frozen=True, slots=True)
class _TerminalJobSettlement:
    source: _TerminalJobSource
    conversation_id: str
    request_id: str
    response_id: str
    call_id: str
    parent_call_id: str | None
    root_call_id: str
    tool_name: str
    part_type: str


@dataclass(frozen=True, slots=True)
class _ReclaimedNestedRequestSource:
    session: Any
    transaction: Any
    tenant_name: str
    job_id: str
    job_metadata_json: bytes
    conversation_id: str
    scope_partition_key: str | None
    request_id: str
    call_id: str
    parent_call_id: str
    job_parent_call_id: str | None
    root_call_id: str | None
    tool_name: str
    job_tool_name: str
    completed_at: datetime
    response_json: bytes


@dataclass(frozen=True, slots=True)
class _ReclaimedNestedRequestSettlement:
    source: _ReclaimedNestedRequestSource
    response_id: str


_terminal_job_settlement: ContextVar[_TerminalJobSettlement | None] = ContextVar(
    "terminal_job_settlement", default=None
)
_reclaimed_nested_request_settlement: ContextVar[_ReclaimedNestedRequestSettlement | None] = ContextVar(
    "reclaimed_nested_request_settlement", default=None
)


def _settlement_transaction(session: Any) -> Any:
    transaction = session.sync_session.get_nested_transaction() or session.sync_session.get_transaction()
    if transaction is None or not transaction.is_active:
        raise _lost("Terminal settlement requires its actual active transaction")
    return transaction


async def load_recovered_job_settlements_in_session(
    session: Any, job_ids: Sequence[str]
) -> dict[str, _TerminalJobSource]:
    """Read exact terminal recovery evidence in one batch, under the sweep's held job locks.

    Only actual IDs returned by the processing-to-terminal UPDATE are passed by
    the recovery owner. Results are private transaction-bound values, not input
    payloads, claims, live issuers or reusable saved authority.
    """

    transaction = _settlement_transaction(session)
    if not job_ids:
        return {}
    rows = (
        await session.execute(
            sa.text("""
        SELECT jobs.id, jobs.status AS job_status, jobs.created_by_user_id, jobs.metadata,
               jobs.completed_at AS recovery_at, jobs.error AS job_error,
               jobs.abandonment_reason, jobs.claim_token, jobs.lease_expires_at, jobs.failed_attempts,
               items.item_index, items.status, items.result, items.error, items.processed_at
        FROM batch_jobs jobs LEFT JOIN batch_job_items items ON items.job_id=jobs.id
        WHERE jobs.id=ANY(CAST(:job_ids AS VARCHAR(255)[]))
        ORDER BY jobs.id, items.item_index
        FOR UPDATE OF jobs
    """),
            {"job_ids": list(job_ids)},
        )
    ).fetchall()
    grouped: dict[str, list[Any]] = {}
    for row in rows:
        grouped.setdefault(row.id, []).append(row)
    if set(grouped) != set(job_ids):
        raise _lost("Terminal recovery source rows are missing")
    sources: dict[str, _TerminalJobSource] = {}
    for job_id, job_rows in grouped.items():
        row = job_rows[0]
        items = [item for item in job_rows if item.item_index is not None]
        status, error = _classify_stale_async_items(
            item_count=len(items),
            all_completed=bool(items) and all(item.status == "completed" for item in items),
            any_failed=any(item.status == "failed" for item in items),
            any_cancelled=any(item.status == "cancelled" for item in items),
        )
        if row.abandonment_reason == "stale_recovery_exhausted":
            if status is not None or row.failed_attempts < ASYNC_STALE_RECOVERY_MAX_ATTEMPTS:
                raise _lost("Exhausted recovery conflicts with its persisted item or retry evidence")
            status, error = "failed", STALE_ASYNC_RECOVERY_EXHAUSTED_ERROR
        if (
            status is None
            or row.job_status != status
            or row.job_error != error
            or row.abandonment_reason not in {"lease_expired", "stale_recovery_exhausted"}
            or row.claim_token is not None
            or row.lease_expires_at is not None
            or row.recovery_at is None
        ):
            raise _lost("Terminal recovery no longer matches its persisted classification")
        result = _recovered_background_result(status, items, error)
        output = background_result_output_data(result)
        extra = background_result_extra_metadata(result)
        processed = [item.processed_at for item in items if item.processed_at is not None]
        if processed:
            completed_at = max(processed)
        else:
            completed_at = row.recovery_at
            extra = {**(extra if extra is not None else {}), "completed_at_source": "stale_recovery_sweep"}
        response = {
            "status": status,
            "output_data": output,
            "error_info": None if status in {"completed", "cancelled"} else output,
        }
        if extra is not None:
            response["extra_metadata"] = extra
        sources[job_id] = _TerminalJobSource(
            session,
            transaction,
            resolved_tenant_name(),
            job_id,
            row.created_by_user_id,
            canonical_json_bytes(row.metadata),
            row.abandonment_reason,
            status,
            as_utc_aware(completed_at),
            canonical_json_bytes(response),
        )
    return sources


def _reclaimed_sub_agent_scope(
    row: Mapping[str, Any], *, async_job_id: Callable[[str, str, str], str], job_id_prefix: str
) -> dict[str, Any]:
    """Validate one reclaimed sub-agent job against its queued recovery evidence and return its request scope."""
    metadata = row["metadata"]
    config = metadata.get("config") if isinstance(metadata, dict) else None
    if not isinstance(metadata, dict) or metadata.get("operation") != "sub_agent_async":
        raise _lost("Reclaimed nested settlement received a non-sub-agent job")
    if (
        row["status"] != "queued"
        or row["started_at"] is not None
        or row["completed_at"] is not None
        or row["claim_token"] is not None
        or row["claim_started_at"] is not None
        or row["lease_expires_at"] is not None
        or row["heartbeat_at"] is not None
        or row["abandonment_reason"] != "lease_expired"
        or not isinstance(config, dict)
    ):
        raise _lost("Reclaimed sub-agent job no longer matches its queued recovery evidence")
    conversation_id = _identity(config.get("conversation_id"))
    call_id = _identity(config.get("tool_call_id"))
    tool_name = _identity(config.get("tool_name"))
    parent_call_id = None if config.get("parent_call_id") is None else _identity(config["parent_call_id"])
    root_call_id = None if config.get("root_call_id") is None else _identity(config["root_call_id"])
    scope_partition_key = config.get("scope_partition_key")
    if "scope_partition_key" in config and scope_partition_key is not None and not is_exact_str(scope_partition_key):
        raise _lost("Reclaimed sub-agent scope partition is malformed")
    if row["id"] != async_job_id(job_id_prefix, conversation_id, call_id):
        raise _lost("Reclaimed sub-agent job does not identify its execution request")
    return {
        "job_id": row["id"],
        "metadata_json": canonical_json_bytes(metadata),
        "conversation_id": conversation_id,
        "call_id": call_id,
        "parent_call_id": parent_call_id,
        "root_call_id": root_call_id,
        "tool_name": tool_name,
        "scope_partition_key": scope_partition_key,
        "scope_partition_key_present": "scope_partition_key" in config,
        "owner_request_id": build_execution_part_id(conversation_id, call_id),
    }


async def load_reclaimed_sub_agent_nested_requests_in_session(
    session: Any, reclaimed_jobs: Sequence[Mapping[str, Any]], *, completed_at: datetime
) -> list[_ReclaimedNestedRequestSource]:
    """Load nested requests using only rows returned by this transaction's reclaim UPDATE."""

    transaction = _settlement_transaction(session)
    tenant_name = _identity(resolved_tenant_name())
    job_ids = [_identity(row["id"]) for row in reclaimed_jobs]
    if len(job_ids) != len(set(job_ids)):
        raise _lost("Reclaimed nested settlement requires exact unique job IDs")
    if not job_ids:
        return []

    scopes = [
        _reclaimed_sub_agent_scope(row, async_job_id=async_job_id, job_id_prefix=SUB_AGENT_ASYNC_JOB_ID_PREFIX)
        for row in sorted(reclaimed_jobs, key=lambda row: row["id"])
    ]
    conversation_ids = sorted({scope["conversation_id"] for scope in scopes})
    conversation_rows = await session.execute(
        sa.text(
            "SELECT id, scope_partition_key FROM conversations "
            "WHERE id = ANY(CAST(:ids AS VARCHAR(255)[])) ORDER BY id FOR UPDATE"
        ),
        {"ids": conversation_ids},
    )
    conversations_by_id = {row.id: row.scope_partition_key for row in conversation_rows.fetchall()}
    for scope in scopes:
        if scope["scope_partition_key_present"] and scope["scope_partition_key"] != conversations_by_id.get(
            scope["conversation_id"]
        ):
            raise _lost("Reclaimed sub-agent job belongs to another conversation scope partition")
    scopes = [scope for scope in scopes if scope["conversation_id"] in conversations_by_id]
    if not scopes:
        return []

    owner_result = await session.execute(
        sa.text(_RECLAIMED_SUB_AGENT_OWNER_REQUESTS_SQL),
        {
            "job_ids": [scope["job_id"] for scope in scopes],
            "conversation_ids": [scope["conversation_id"] for scope in scopes],
            "owner_request_ids": [scope["owner_request_id"] for scope in scopes],
            "call_ids": [scope["call_id"] for scope in scopes],
            "parent_call_ids": [scope["parent_call_id"] for scope in scopes],
            "root_call_ids": [scope["root_call_id"] for scope in scopes],
            "tool_names": [scope["tool_name"] for scope in scopes],
        },
    )
    valid_job_ids = {row.job_id for row in owner_result.fetchall()}
    scopes = [scope for scope in scopes if scope["job_id"] in valid_job_ids]
    if not scopes:
        return []
    nested_result = await session.execute(
        sa.text(_RECLAIMED_SUB_AGENT_NESTED_REQUESTS_SQL),
        {
            "job_ids": [scope["job_id"] for scope in scopes],
            "conversation_ids": [scope["conversation_id"] for scope in scopes],
            "parent_call_ids": [scope["call_id"] for scope in scopes],
            "root_call_ids": [scope["root_call_id"] for scope in scopes],
            "completion_handler": HANDLER_COMPLETE_EXECUTION_PART,
        },
    )
    rows = nested_result.mappings().all()
    completed_at = as_utc_aware(completed_at)
    response_json = canonical_json_bytes(
        {
            "status": "failed",
            "output_data": None,
            "error_info": _RECLAIMED_NESTED_REQUEST_ERROR,
            "extra_metadata": _RECLAIMED_NESTED_REQUEST_METADATA,
        }
    )
    scopes_by_job_id = {scope["job_id"]: scope for scope in scopes}
    sources: list[_ReclaimedNestedRequestSource] = []
    for row in rows:
        scope = scopes_by_job_id[row["job_id"]]
        if (
            row["conversation_id"] != scope["conversation_id"]
            or row["parent_call_id"] != scope["call_id"]
            or row["root_call_id"] != scope["root_call_id"]
            or row["id"] != build_execution_part_id(row["conversation_id"], row["call_id"])
        ):
            raise _lost("Nested request does not match its reclaimed sub-agent scope")
        sources.append(
            _ReclaimedNestedRequestSource(
                session=session,
                transaction=transaction,
                tenant_name=tenant_name,
                job_id=row["job_id"],
                job_metadata_json=scope["metadata_json"],
                conversation_id=row["conversation_id"],
                scope_partition_key=conversations_by_id[row["conversation_id"]],
                request_id=row["id"],
                call_id=row["call_id"],
                parent_call_id=row["parent_call_id"],
                job_parent_call_id=scope["parent_call_id"],
                root_call_id=row["root_call_id"],
                tool_name=_identity(row["tool_name"]),
                job_tool_name=scope["tool_name"],
                completed_at=completed_at,
                response_json=response_json,
            )
        )
    return sources


@asynccontextmanager
async def _terminal_job_settlement_in_session(
    session: Any, source: _TerminalJobSource
) -> AsyncIterator[datetime | None]:
    """Bind an exact pair only; None grants no frame when the transcript target is absent."""

    if (
        source.session is not session
        or source.transaction is not _settlement_transaction(session)
        or source.tenant_name != resolved_tenant_name()
        or _terminal_job_settlement.get() is not None
    ):
        raise _lost("Terminal settlement cannot adopt another transaction or tenant")
    metadata = json.loads(source.metadata_json)
    _identity(source.owner_id)
    if not isinstance(metadata, dict):
        raise _lost("Terminal settlement job has no metadata")
    config = metadata.get("config")
    operation = metadata.get("operation")
    if not isinstance(config, dict) or operation not in {"tool_async", "sub_agent_async"}:
        raise _lost("Terminal settlement requires a background execution")
    conversation_id = _identity(config.get("conversation_id"))
    call_id = _identity(config.get("tool_call_id"))
    tool_name = _identity(config.get("tool_name"))
    root_call_id = call_id if config.get("root_call_id") is None else _identity(config["root_call_id"])
    parent_call_id = config.get("parent_call_id")
    if parent_call_id is not None:
        _identity(parent_call_id)
    prefix = TOOL_ASYNC_JOB_ID_PREFIX if operation == "tool_async" else SUB_AGENT_ASYNC_JOB_ID_PREFIX
    if source.job_id != async_job_id(prefix, conversation_id, call_id):
        raise _lost("Terminal settlement job does not identify its request")
    # No claim survives terminal cleanup. Retain job -> conversation -> request
    # lock order without manufacturing a root lease or a producer seal.
    conversation = await session.scalar(
        sa.text("SELECT id FROM conversations WHERE id=:id FOR UPDATE"), {"id": conversation_id}
    )
    if conversation is None:
        yield None
        return
    request_id = build_execution_part_id(conversation_id, call_id)
    request = (
        (
            await session.execute(
                sa.text("""
        SELECT conversation_id, call_id, parent_call_id, root_call_id, tool_name, part_type
        FROM conversation_parts WHERE id=:id FOR UPDATE
    """),
                {"id": request_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if request is None:
        yield None
        return
    part_type = "tool_request" if operation == "tool_async" else "sub_agent_request"
    if (
        request["conversation_id"] != conversation_id
        or request["call_id"] != call_id
        or request["root_call_id"] != root_call_id
        or request["parent_call_id"] != parent_call_id
        or request["part_type"] != part_type
        or request["tool_name"] != tool_name
    ):
        raise _lost("Terminal settlement does not match its persisted request")
    frame = _TerminalJobSettlement(
        source,
        conversation_id,
        request_id,
        build_execution_response_part_id(request_id),
        call_id,
        parent_call_id,
        root_call_id,
        tool_name,
        part_type,
    )
    token = _terminal_job_settlement.set(frame)
    try:
        yield source.completed_at
    finally:
        _terminal_job_settlement.reset(token)


@asynccontextmanager
async def cancelled_job_settlement_in_session(
    session: Any, *, job_id: str, owner_id: str | None, metadata: Mapping[str, object]
) -> AsyncIterator[datetime | None]:
    """Settle only this actual cancellation; absent targets grant no frame or write authority."""

    transaction = _settlement_transaction(session)
    row = (
        (
            await session.execute(
                sa.text("""
        SELECT status, created_by_user_id, metadata, completed_at, abandonment_reason
        FROM batch_jobs WHERE id=:job_id FOR UPDATE
    """),
                {"job_id": job_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if (
        row is None
        or row["status"] != "cancelled"
        or row["created_by_user_id"] != owner_id
        or canonical_json_bytes(row["metadata"]) != canonical_json_bytes(metadata)
        or row["completed_at"] is None
        or row["abandonment_reason"] != "cancelled"
    ):
        raise _lost("Cancellation settlement does not own the cancelled job")
    result = {"cancelled": True, "status": "cancelled", "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED}
    source = _TerminalJobSource(
        session,
        transaction,
        resolved_tenant_name(),
        job_id,
        owner_id,
        canonical_json_bytes(metadata),
        "cancelled",
        "cancelled",
        as_utc_aware(row["completed_at"]),
        canonical_json_bytes(
            {
                "status": "cancelled",
                "error_info": None,
                "output_data": background_result_output_data(result),
                "extra_metadata": background_result_extra_metadata(result),
            }
        ),
    )
    async with _terminal_job_settlement_in_session(session, source) as completed_at:
        yield completed_at


@asynccontextmanager
async def recovered_job_settlement_in_session(
    session: Any, source: _TerminalJobSource
) -> AsyncIterator[datetime | None]:
    """Use only server-loaded stale-recovery evidence; never accept a caller result dictionary."""
    if source.abandonment_reason not in {"lease_expired", "stale_recovery_exhausted"}:
        raise _lost("Recovery settlement requires actual stale-recovery evidence")
    async with _terminal_job_settlement_in_session(session, source) as completed_at:
        yield completed_at


@asynccontextmanager
async def reclaimed_sub_agent_nested_request_settlement_in_session(
    session: Any, source: _ReclaimedNestedRequestSource
) -> AsyncIterator[datetime]:
    """Authorize one exact nested request from a successful same-transaction reclaim."""

    if (
        not isinstance(source, _ReclaimedNestedRequestSource)
        or source.session is not session
        or source.transaction is not _settlement_transaction(session)
        or source.tenant_name != resolved_tenant_name()
        or _terminal_job_settlement.get() is not None
        or _reclaimed_nested_request_settlement.get() is not None
    ):
        raise _lost("Nested recovery settlement cannot adopt another transaction, tenant or frame")
    metadata = json.loads(source.job_metadata_json)
    config = metadata.get("config") if isinstance(metadata, dict) else None
    parent_call_id = (
        None
        if not isinstance(config, dict) or config.get("parent_call_id") is None
        else _identity(config["parent_call_id"])
    )
    root_call_id = (
        None
        if not isinstance(config, dict) or config.get("root_call_id") is None
        else _identity(config["root_call_id"])
    )
    if (
        not isinstance(metadata, dict)
        or canonical_json_bytes(metadata) != source.job_metadata_json
        or metadata.get("operation") != "sub_agent_async"
        or not isinstance(config, dict)
        or _identity(config.get("conversation_id")) != source.conversation_id
        or _identity(config.get("tool_call_id")) != source.parent_call_id
        or _identity(config.get("tool_name")) != source.job_tool_name
        or parent_call_id != source.job_parent_call_id
        or root_call_id != source.root_call_id
        or ("scope_partition_key" in config and config["scope_partition_key"] != source.scope_partition_key)
        or source.job_id != async_job_id(SUB_AGENT_ASYNC_JOB_ID_PREFIX, source.conversation_id, config["tool_call_id"])
        or source.request_id != build_execution_part_id(source.conversation_id, source.call_id)
        or source.response_json
        != canonical_json_bytes(
            {
                "status": "failed",
                "output_data": None,
                "error_info": _RECLAIMED_NESTED_REQUEST_ERROR,
                "extra_metadata": _RECLAIMED_NESTED_REQUEST_METADATA,
            }
        )
    ):
        raise _lost("Nested recovery evidence does not match its exact reclaimed scope")
    frame = _ReclaimedNestedRequestSettlement(source, build_execution_response_part_id(source.request_id))
    token = _reclaimed_nested_request_settlement.set(frame)
    try:
        yield source.completed_at
    finally:
        _reclaimed_nested_request_settlement.reset(token)


async def fence_execution_completion_in_session(
    session: Any,
    request: Any,
    response_id: str,
    request_updates: Mapping[str, object],
    response_updates: Mapping[str, object],
) -> None:
    """Recovery settles only its exact pair; other completions need their actual writer."""
    terminal_frame = _terminal_job_settlement.get()
    reclaimed_frame = _reclaimed_nested_request_settlement.get()
    if terminal_frame is None and reclaimed_frame is None:
        await fence_part_writer_in_session(session, request)
        return

    if terminal_frame is not None and reclaimed_frame is not None:
        raise _lost("Execution completion cannot combine settlement authorities")
    if reclaimed_frame is not None:
        source = reclaimed_frame.source
        if (
            source.session is not session
            or source.transaction is not _settlement_transaction(session)
            or source.tenant_name != resolved_tenant_name()
            or request.id != source.request_id
            or response_id != reclaimed_frame.response_id
            or request.conversation_id != source.conversation_id
            or request.call_id != source.call_id
            or request.root_call_id != source.root_call_id
            or request.parent_call_id != source.parent_call_id
            or request.tool_name != source.tool_name
            or request.part_type != "tool_request"
            or set(request_updates) != {"status", "completed_at"}
            or request_updates.get("status") != "failed"
            or request_updates.get("completed_at") != source.completed_at
            or response_updates.get("completed_at") != source.completed_at
            or canonical_json_bytes({key: value for key, value in response_updates.items() if key != "completed_at"})
            != source.response_json
        ):
            raise _lost("Nested recovery cannot authorize this transaction, target or payload")
        return

    if terminal_frame is None:
        raise _lost("Terminal settlement frame is missing")
    frame = terminal_frame
    source = frame.source
    if (
        source.session is not session
        or source.transaction is not _settlement_transaction(session)
        or source.tenant_name != resolved_tenant_name()
        or request.id != frame.request_id
        or response_id != frame.response_id
        or request.conversation_id != frame.conversation_id
        or request.call_id != frame.call_id
        or request.root_call_id != frame.root_call_id
        or request.parent_call_id != frame.parent_call_id
        or request.tool_name != frame.tool_name
        or request.part_type != frame.part_type
        or set(request_updates) != {"status", "completed_at"}
        or request_updates.get("status") != source.status
        or request_updates.get("completed_at") != source.completed_at
        or response_updates.get("completed_at") != source.completed_at
        or canonical_json_bytes({key: value for key, value in response_updates.items() if key != "completed_at"})
        != source.response_json
    ):
        raise _lost("Terminal settlement cannot authorize this transaction, target or payload")
