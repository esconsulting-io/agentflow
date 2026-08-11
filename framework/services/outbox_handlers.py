"""Outbox handler registrations for durable background writes.

Three streaming-path handlers cover hot-path execution writes:
``complete_execution_part``, ``record_text_segment`` (writes
``agent_text``), and ``record_reasoning_segment`` (writes
``agent_reasoning``). ``record_llm_usage`` writes one row per LiteLLM call
into ``llm_usage_events``. Artifact goal handlers enqueue deterministic
batch jobs after a durable artifact action has already been recorded.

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

import base64
from datetime import datetime
import json
from typing import Any

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from framework.database._sqlstate import PG_FOREIGN_KEY_VIOLATION, PG_UNIQUE_VIOLATION, constraint_name, sqlstate
from framework.database.connection import get_current_tenant, get_database
from framework.logging.enhanced_logger import get_logger
from framework.services.artifact_service import ARTIFACT_WRITE_ACCESS_LEVEL
from framework.services.execution_service import ExecutionService
from framework.services.outbox_service import OutboxPostCommit, register_outbox_handler
from framework.services.run_callback_delivery import RUN_CALLBACK_HANDLER, deliver_run_callback
from framework.utils.datetime_utils import as_utc_aware, as_utc_naive
from framework.utils.validation import require_non_empty_str

logger = get_logger()


async def _conversation_exists(conversation_id: Any) -> bool:
    """Cheap existence probe for the payload's conversation row.

    Runs in a fresh session because the IntegrityError that triggered this
    check has already aborted the in-flight transaction.
    """
    if not conversation_id:
        return False
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text("SELECT 1 FROM conversations WHERE id = :conversation_id"),
            {"conversation_id": conversation_id},
        )
        return result.scalar_one_or_none() is not None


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
            )
            return False
        logger.warning(
            f"{handler} dropped: referenced conversation "
            f"{conversation_id!r} no longer exists "
            f"(part_id={payload.get('part_id')!r})",
        )
        return True
    return False


# Handler names are stored in the DB as strings; changing them is a
# rolling-deploy hazard (rows enqueued under the old name would become
# "unknown handler" on the new code). The Python helpers were renamed to
# reflect agent_text/agent_reasoning, but these persisted handler names
# intentionally keep their original values so queued rows continue to drain.
HANDLER_COMPLETE_EXECUTION_PART = "complete_execution_part"
HANDLER_RECORD_AGENT_TEXT_SEGMENT = "record_text_segment"
HANDLER_RECORD_AGENT_REASONING_SEGMENT = "record_reasoning_segment"
HANDLER_RECORD_LLM_USAGE = "record_llm_usage"
HANDLER_RECORD_LLM_REQUEST_SNAPSHOT = "record_llm_request_snapshot"
HANDLER_ARTIFACT_ACTION_FOLLOW_UP = "artifact_action_follow_up"
HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION = "goal_progress_after_artifact_action"
HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP = "trigger_background_follow_up"
HANDLER_TRIGGER_CHILD_MESSAGE_WAKE = "trigger_child_message_wake"


# ``llm_usage_events`` columns that the payload MUST carry explicitly.
# Everything else is either NULL-able, has a server default, or is a
# nullable attribution/metadata column. Keep this list in sync with
# migration ``0029_llm_usage_events``.
_LLM_USAGE_REQUIRED_FIELDS: tuple[str, ...] = (
    "tenant_name",
    "principal_type",
    "provider",
    "model_name",
    "pricing_version",
)
_LLM_USAGE_IDEMPOTENCY_FIELD = "usage_event_key"
_LLM_USAGE_CREATED_AT_FIELD = "created_at"

# Token / cost columns the server defaults to 0, but the writer fills
# explicitly so cost rollups always see a number rather than relying on
# DB-side defaults. Listed here so the INSERT is a single bind-list rather
# than hand-maintained column-by-column SQL.
_LLM_USAGE_TOKEN_COLUMNS: tuple[str, ...] = (
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)
_LLM_USAGE_COST_COLUMNS: tuple[str, ...] = (
    "input_cost_usd",
    "output_cost_usd",
    "cached_cost_usd",
    "cache_write_cost_usd",
    "total_cost_usd",
)
# Optional (NULL-able) attribution / diagnostic columns. Writers may omit
# any subset; the handler passes ``NULL`` through when absent.
_LLM_USAGE_OPTIONAL_COLUMNS: tuple[str, ...] = (
    "user_id",
    "agent_id",
    "agent_name",
    "conversation_id",
    "call_id",
    "duration_ms",
    "error_type",
)


def _outbox_parse_iso(value: Any, field_name: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Outbox {field_name} must be an ISO datetime string")
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"Outbox {field_name} must be an ISO datetime string") from exc


def _outbox_naive_datetime(value: Any, field_name: str) -> datetime | None:
    """Parse an ISO string for a ``timestamp without time zone`` column.

    ``conversation_parts.started_at`` / ``completed_at`` are naive UTC by
    design, so normalize to naive UTC.
    """
    parsed = _outbox_parse_iso(value, field_name)
    return as_utc_naive(parsed) if parsed is not None else None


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


def _outbox_bool(value: Any, field_name: str) -> bool | None:
    if value is None:
        return None
    if type(value) is not bool:
        raise ValueError(f"Outbox {field_name} must be a bool")
    return value


def _outbox_non_negative_int(value: Any, field_name: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ValueError(f"Outbox {field_name} must be a non-negative int")
    return value


def _outbox_usage_int(value: Any, field_name: str) -> int:
    if value is None:
        return 0
    if type(value) is not int or value < 0:
        raise ValueError(f"record_llm_usage payload {field_name!r} must be a non-negative int")
    return value


def _outbox_usage_cost(value: Any, field_name: str) -> float:
    if value is None:
        return 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValueError(f"record_llm_usage payload {field_name!r} must be a non-negative number")
    return float(value)


async def _validate_artifact_action_user(*, conversation_id: str, user_id: str, artifact_action_part_id: str) -> None:
    db = await get_database()
    has_access = await db.verify_conversation_access(
        conversation_id,
        user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
    )
    if not has_access:
        raise PermissionError("Artifact action user cannot access the conversation")

    artifact_action_part = await db.get_conversation_part(artifact_action_part_id)
    if artifact_action_part is None:
        raise ValueError("Artifact action context part was not found")
    if artifact_action_part.conversation_id != conversation_id:
        raise ValueError("Artifact action context part does not belong to the conversation")
    if artifact_action_part.part_type != "system_event":
        raise ValueError("Artifact action context part must be a system event")
    if artifact_action_part.extra_metadata.get("trigger_type") != "artifact_action":
        raise ValueError("Artifact action context part must be an artifact action")


async def _complete_execution_part(payload: dict[str, Any], *, session: Any | None = None) -> None:
    extra_metadata = None
    if payload.get("extra_metadata") is not None:
        extra_metadata = _outbox_json_object(payload["extra_metadata"], "extra_metadata")
    await ExecutionService.complete_execution_part(
        part_id=payload["part_id"],
        output_data=payload.get("output_data"),
        error_info=payload.get("error_info"),
        status=payload.get("status", "completed"),
        extra_metadata=extra_metadata,
        # Stamped by the producer when the work finished, not by this worker
        # when the row is applied — the gap between the two is outbox lag and
        # does not belong in the execution's duration.
        completed_at=_outbox_naive_datetime(payload.get("completed_at"), "completed_at"),
        session=session,
    )


async def _record_agent_text_segment(payload: dict[str, Any], *, session: Any | None = None) -> None:
    # Defense in depth: empty content would insert a zero-length text row.
    # The agent.py call site already guards on ``turn_result.content`` but
    # the payload could get here via a broken enqueue. Short-circuit.
    if not payload.get("content"):
        return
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
            started_at=_outbox_naive_datetime(payload.get("started_at"), "started_at"),
            completed_at=_outbox_naive_datetime(payload.get("completed_at"), "completed_at"),
            session=session,
            reflection_forced_final=_outbox_bool(payload.get("reflection_forced_final"), "reflection_forced_final"),
            reflection_rejected_count=_outbox_non_negative_int(
                payload.get("reflection_rejected_count"), "reflection_rejected_count"
            ),
        )
    except IntegrityError as exc:
        if not await _absorb_integrity_error(exc, "record_agent_text_segment", payload):
            raise


async def _record_agent_reasoning_segment(payload: dict[str, Any], *, session: Any | None = None) -> None:
    # Reasoning segments are first-class transcript parts. The original helper
    # lived on ``Agent`` and mirrored ``record_agent_text_segment`` one-to-one after
    # computing the seq fallback — replicate that resolution here so the outbox
    # payload remains stable.
    if not payload.get("content"):
        return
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
            started_at=_outbox_naive_datetime(payload.get("started_at"), "started_at"),
            completed_at=_outbox_naive_datetime(payload.get("completed_at"), "completed_at"),
            session=session,
        )
    except IntegrityError as exc:
        if not await _absorb_integrity_error(exc, "record_agent_reasoning_segment", payload):
            raise


async def _record_llm_usage(payload: dict[str, Any], *, session: Any | None = None) -> None:
    """Insert one row into ``llm_usage_events`` for the current tenant.

    The writer (landing in PR 3) calls ``enqueue_outbox`` once per LiteLLM
    call with the full column set (tokens, per-bucket cost, pricing_version,
    duration, success flag, optional attribution + metadata). This handler
    uses the caller's outbox transaction when one is supplied, otherwise opens
    a per-tenant session via ``get_database()`` and issues a thin raw SQL
    INSERT.

    Design choices:
    - No ORM model. The table is append-only, the writer must be cheap, and
      adding a model would only serve querying (admin UI, PR 4). Keep hot
      path overhead minimal by generating SQL directly.
    - Required attribution fields (``tenant_name``, ``principal_type``,
      ``provider``, ``model_name``, ``pricing_version``) raise ``KeyError``
      on absence. Per engineering rules: no silent defaults for data we
      actually need. A payload that's missing these is a bug in the writer
      and should surface as a handler failure so the outbox retries + logs.
      ``usage_event_key`` is mandatory; accepting usage events without an
      idempotency key can hide duplicate accounting writes.
    - ``metadata`` is encoded as JSON text and cast to jsonb at the DB
      boundary — matches the style used for ``persistence_outbox.payload``
      in ``outbox_service.py``. Defaults to empty dict so the NOT NULL
      column always has a valid value.
    """
    missing = [field for field in _LLM_USAGE_REQUIRED_FIELDS if not payload.get(field)]
    if missing:
        raise KeyError(f"record_llm_usage payload missing required fields: {sorted(missing)}")

    usage_event_key = payload.get(_LLM_USAGE_IDEMPOTENCY_FIELD)
    if not usage_event_key:
        raise KeyError("record_llm_usage payload missing required idempotency field: usage_event_key")

    params: dict[str, Any] = {field: payload[field] for field in _LLM_USAGE_REQUIRED_FIELDS}
    params[_LLM_USAGE_IDEMPOTENCY_FIELD] = usage_event_key
    created_at = _outbox_aware_datetime(payload.get(_LLM_USAGE_CREATED_AT_FIELD), _LLM_USAGE_CREATED_AT_FIELD)
    if created_at is not None:
        params[_LLM_USAGE_CREATED_AT_FIELD] = created_at
    # ``success`` has a DB default of FALSE, but the writer always knows
    # which branch it's on — require it to say so explicitly. Silently
    # defaulting here would mean a writer that forgets the flag records
    # every call as a failure, which would corrupt the failure-rate signal.
    if "success" not in payload or not isinstance(payload["success"], bool):
        raise KeyError(
            f"record_llm_usage payload requires bool 'success' field; got {type(payload.get('success')).__name__}"
        )
    params["success"] = payload["success"]

    # Token / cost columns are NOT NULL with a server default of 0. Writers
    # fill them explicitly in the normal path; if the payload omits them we
    # bind 0 here so we never send ``None`` against a NOT NULL column. This
    # is a defaulted-column default, not nullish coalescing over required
    # data — the rule against silent defaults applies to the attribution
    # fields enforced above.
    for col in _LLM_USAGE_TOKEN_COLUMNS:
        value = payload.get(col, 0)
        params[col] = _outbox_usage_int(value, col)
    for col in _LLM_USAGE_COST_COLUMNS:
        value = payload.get(col, 0)
        params[col] = _outbox_usage_cost(value, col)
    for col in _LLM_USAGE_OPTIONAL_COLUMNS:
        params[col] = payload.get(col)

    metadata = payload.get("metadata", {})
    if metadata is None:
        metadata = {}
    if not isinstance(metadata, dict):
        raise TypeError(f"record_llm_usage payload 'metadata' must be a dict, got {type(metadata).__name__}")
    # json.dumps up front so the driver receives a string we cast to jsonb
    # server-side; binding the dict directly would force SQLAlchemy to
    # infer the column type and can collide with the explicit ``CAST(...
    # AS jsonb)`` in our SQL.
    params["metadata"] = json.dumps(metadata)
    pricing_basis = payload.get("pricing_basis", {})
    if pricing_basis is None:
        pricing_basis = {}
    if not isinstance(pricing_basis, dict):
        raise TypeError(f"record_llm_usage payload 'pricing_basis' must be a dict, got {type(pricing_basis).__name__}")
    params["pricing_basis"] = json.dumps(pricing_basis)

    columns = (
        [_LLM_USAGE_IDEMPOTENCY_FIELD]
        + ([_LLM_USAGE_CREATED_AT_FIELD] if _LLM_USAGE_CREATED_AT_FIELD in params else [])
        + list(_LLM_USAGE_REQUIRED_FIELDS)
        + ["success"]
        + list(_LLM_USAGE_TOKEN_COLUMNS)
        + list(_LLM_USAGE_COST_COLUMNS)
        + list(_LLM_USAGE_OPTIONAL_COLUMNS)
        + ["metadata", "pricing_basis"]
    )
    # JSONB columns need a cast; the rest are simple binds.
    values_sql = ", ".join(
        f"CAST(:{col} AS jsonb)" if col in {"metadata", "pricing_basis"} else f":{col}" for col in columns
    )
    sql = (
        f"INSERT INTO llm_usage_events ({', '.join(columns)}) VALUES ({values_sql}) "
        "ON CONFLICT (tenant_name, usage_event_key) WHERE usage_event_key IS NOT NULL DO NOTHING"
    )

    if session is not None:
        await session.execute(sa.text(sql), params)
    else:
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(sa.text(sql), params)
            await session.commit()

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


def _missing_llm_request_snapshot_fields(payload: dict[str, Any], fields: tuple[str, ...]) -> list[str]:
    return [field for field in fields if field not in payload or payload[field] is None or payload[field] == ""]


async def _upsert_request_blob(session: Any, *, blob_hash_hex: str, blob_b64: str, byte_size: Any) -> None:
    """Content-addressed blob upsert. ``hash`` is the SHA-256 of the uncompressed
    content; ``content`` is the gzip-compressed bytes; ``byte_size`` is the
    uncompressed logical size. Idempotent via ``ON CONFLICT (hash) DO NOTHING``
    so prompt-prefix/tool blobs shared across a conversation are stored once."""
    if type(byte_size) is not int or byte_size < 0:
        raise ValueError(f"record_llm_request_snapshot blob byte_size must be a non-negative int, got {byte_size!r}")
    await session.execute(
        sa.text(
            "INSERT INTO llm_request_blobs (hash, content, byte_size) "
            "VALUES (:hash, :content, :byte_size) ON CONFLICT (hash) DO NOTHING"
        ),
        {
            "hash": bytes.fromhex(blob_hash_hex),
            "content": base64.b64decode(blob_b64),
            "byte_size": byte_size,
        },
    )


async def _record_llm_request_snapshot(payload: dict[str, Any], *, session: Any | None = None) -> None:
    """Upsert the prompt-prefix + tool blobs and write one ``llm_request_snapshots`` row.

    The writer (``framework.services.llm_request_snapshot_service``) enqueues one
    event per LLM call carrying hex hashes, the gzip+base64 prefix/tool blobs,
    and the request ``params``. Required fields raise ``KeyError`` on absence
    (no silent defaults for data we need); the snapshot row is idempotent via
    ``ON CONFLICT (usage_event_key) DO NOTHING`` so a handler retry collapses to
    a no-op. ``tools_hash`` is NULL-able — calls without tools omit it.
    """
    missing = _missing_llm_request_snapshot_fields(payload, _LLM_REQUEST_SNAPSHOT_REQUIRED_FIELDS)
    if missing:
        raise KeyError(f"record_llm_request_snapshot payload missing required fields: {sorted(missing)}")

    params = _outbox_json_object(payload.get("params"), "params")
    created_at = _outbox_aware_datetime(payload.get("created_at"), "created_at")
    tools_hash_hex = payload.get("tools_hash")

    async def _apply(active_session: Any) -> None:
        await _upsert_request_blob(
            active_session,
            blob_hash_hex=payload["system_hash"],
            blob_b64=payload["system_blob_b64"],
            byte_size=payload["system_byte_size"],
        )
        if tools_hash_hex is not None:
            if not tools_hash_hex:
                raise KeyError("record_llm_request_snapshot payload has blank tools_hash")
            missing_tools = _missing_llm_request_snapshot_fields(payload, ("tools_blob_b64", "tools_byte_size"))
            if missing_tools:
                raise KeyError(
                    f"record_llm_request_snapshot payload missing required tool fields: {sorted(missing_tools)}"
                )
            await _upsert_request_blob(
                active_session,
                blob_hash_hex=tools_hash_hex,
                blob_b64=payload["tools_blob_b64"],
                byte_size=payload["tools_byte_size"],
            )

        snapshot_params: dict[str, Any] = {
            "usage_event_key": payload["usage_event_key"],
            "call_id": payload.get("call_id"),
            "system_hash": bytes.fromhex(payload["system_hash"]),
            "tools_hash": bytes.fromhex(tools_hash_hex) if tools_hash_hex is not None else None,
            "messages_hash": bytes.fromhex(payload["messages_hash"]),
            "rebuild_hash_matched_at_capture": _outbox_bool(
                payload.get("rebuild_hash_matched_at_capture"), "rebuild_hash_matched_at_capture"
            ),
            "params": json.dumps(params),
        }
        # The capture-time HistoryRebuilder verdict is computed at capture (where
        # the rebuild and the as-sent history are defined to agree) and carried in
        # the payload; NULL means no capture-time proof is available, including
        # older queued payloads created before this field existed.
        columns = [
            "usage_event_key",
            "call_id",
            "system_hash",
            "tools_hash",
            "messages_hash",
            "rebuild_hash_matched_at_capture",
            "params",
        ]
        if created_at is not None:
            snapshot_params["created_at"] = created_at
            columns.append("created_at")
        values_sql = ", ".join(f"CAST(:{col} AS jsonb)" if col == "params" else f":{col}" for col in columns)
        await active_session.execute(
            sa.text(
                f"INSERT INTO llm_request_snapshots ({', '.join(columns)}) VALUES ({values_sql}) "
                "ON CONFLICT (usage_event_key) DO NOTHING"
            ),
            snapshot_params,
        )

    if session is not None:
        await _apply(session)
    else:
        db = await get_database()
        async with db.async_session_factory() as own_session:
            await _apply(own_session)
            await own_session.commit()


async def _artifact_action_follow_up(payload: dict[str, Any]) -> None:
    from framework.artifacts.follow_up import ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY, enqueue_artifact_action_follow_up_job

    user_id = require_non_empty_str(payload.get("user_id"), "user_id")
    summary = payload.get("summary")
    if not isinstance(summary, dict):
        raise ValueError("Outbox summary must be a JSON object")

    conversation_id = require_non_empty_str(payload.get("conversation_id"), "conversation_id")
    artifact_action_part_id = require_non_empty_str(
        payload.get(ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY), ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY
    )
    await _validate_artifact_action_user(
        conversation_id=conversation_id,
        user_id=user_id,
        artifact_action_part_id=artifact_action_part_id,
    )
    await enqueue_artifact_action_follow_up_job(
        conversation_id=conversation_id,
        user_id=user_id,
        artifact_id=require_non_empty_str(payload.get("artifact_id"), "artifact_id"),
        artifact_type=require_non_empty_str(payload.get("artifact_type"), "artifact_type"),
        label=require_non_empty_str(payload.get("label"), "label"),
        action_name=require_non_empty_str(payload.get("action_name"), "action_name"),
        event_id=require_non_empty_str(payload.get("event_id"), "event_id"),
        artifact_action_part_id=artifact_action_part_id,
        summary=summary,
        seed_part_id=require_non_empty_str(payload.get("seed_part_id"), "seed_part_id"),
    )


async def _goal_progress_after_artifact_action(payload: dict[str, Any]) -> None:
    from framework.artifacts.follow_up import (
        ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY,
        enqueue_goal_progress_after_artifact_action_job,
    )

    user_id = require_non_empty_str(payload.get("user_id"), "user_id")
    conversation_id = require_non_empty_str(payload.get("conversation_id"), "conversation_id")
    artifact_action_part_id = require_non_empty_str(
        payload.get(ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY), ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY
    )
    await _validate_artifact_action_user(
        conversation_id=conversation_id,
        user_id=user_id,
        artifact_action_part_id=artifact_action_part_id,
    )
    await enqueue_goal_progress_after_artifact_action_job(
        conversation_id=conversation_id,
        user_id=user_id,
        artifact_action_part_id=artifact_action_part_id,
    )


async def _trigger_background_follow_up(payload: dict[str, Any]) -> None:
    from framework.batch.processor import _trigger_agent_background_follow_up

    success = payload.get("success")
    if not isinstance(success, bool):
        raise ValueError("Background follow-up payload success must be a bool")

    await _trigger_agent_background_follow_up(
        job_id=require_non_empty_str(payload.get("job_id"), "job_id"),
        conversation_id=require_non_empty_str(payload.get("conversation_id"), "conversation_id"),
        role=require_non_empty_str(payload.get("role"), "role"),
        tool_name=require_non_empty_str(payload.get("tool_name"), "tool_name"),
        tool_call_id=require_non_empty_str(payload.get("tool_call_id"), "tool_call_id"),
        success=success,
        result=payload.get("result"),
        trigger_type=require_non_empty_str(payload.get("trigger_type"), "trigger_type"),
        trigger_display=require_non_empty_str(payload.get("trigger_display"), "trigger_display"),
    )


async def _trigger_child_message_wake(payload: dict[str, Any], *, session: Any) -> OutboxPostCommit:
    from framework.services.child_message_wake_jobs import (
        child_message_wake_request_payload,
        enqueue_child_message_wake_job,
    )

    if "wants_reply" not in payload:
        raise ValueError("Child-message wake payload requires wants_reply")
    wants_reply = _outbox_bool(payload["wants_reply"], "wants_reply")
    if wants_reply is None:
        raise ValueError("Child-message wake payload wants_reply must be a bool")
    if "seq" not in payload:
        raise ValueError("Child-message wake payload requires seq")
    seq = _outbox_non_negative_int(payload["seq"], "seq")
    if seq is None:
        raise ValueError("Child-message wake payload seq must be a non-negative int")

    user_id = require_non_empty_str(payload.get("user_id"), "user_id")
    child_job_id = require_non_empty_str(payload.get("job_id"), "job_id")
    conversation_id = require_non_empty_str(payload.get("conversation_id"), "conversation_id")
    sub_agent_name = require_non_empty_str(payload.get("sub_agent_name"), "sub_agent_name")
    child_call_id = require_non_empty_str(payload.get("child_call_id"), "child_call_id")
    message = require_non_empty_str(payload.get("message"), "message")
    tenant_id = require_non_empty_str(get_current_tenant(), "tenant_id")
    wake_job_id = await enqueue_child_message_wake_job(
        session=session,
        tenant_id=tenant_id,
        user_id=user_id,
        child_job_id=child_job_id,
        conversation_id=conversation_id,
        sub_agent_name=sub_agent_name,
        child_call_id=child_call_id,
        message=message,
        wants_reply=wants_reply,
        seq=seq,
    )
    request_payload = child_message_wake_request_payload(
        conversation_id=conversation_id,
        child_job_id=child_job_id,
        sub_agent_name=sub_agent_name,
        child_call_id=child_call_id,
        message=message,
        wants_reply=wants_reply,
        seq=seq,
    )

    async def _dispatch() -> None:
        from framework.batch.processor import process_async_job

        await process_async_job(
            wake_job_id,
            request_payload=request_payload,
            tenant_id=tenant_id,
            user_id=user_id,
        )

    return OutboxPostCommit(
        callback=_dispatch,
        description=f"child_message_wake.dispatch[{wake_job_id}]",
    )


def register_default_outbox_handlers() -> None:
    """Register every handler the outbox worker expects at runtime.

    Idempotent via ``register_outbox_handler``'s same-function short-circuit,
    so call this at both import time and in test fixtures without fear.
    """
    register_outbox_handler(HANDLER_COMPLETE_EXECUTION_PART, _complete_execution_part)
    register_outbox_handler(HANDLER_RECORD_AGENT_TEXT_SEGMENT, _record_agent_text_segment)
    register_outbox_handler(HANDLER_RECORD_AGENT_REASONING_SEGMENT, _record_agent_reasoning_segment)
    register_outbox_handler(HANDLER_RECORD_LLM_USAGE, _record_llm_usage)
    register_outbox_handler(HANDLER_RECORD_LLM_REQUEST_SNAPSHOT, _record_llm_request_snapshot)
    register_outbox_handler(HANDLER_ARTIFACT_ACTION_FOLLOW_UP, _artifact_action_follow_up)
    register_outbox_handler(HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION, _goal_progress_after_artifact_action)
    register_outbox_handler(HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, _trigger_background_follow_up)
    register_outbox_handler(HANDLER_TRIGGER_CHILD_MESSAGE_WAKE, _trigger_child_message_wake)
    # Registered here, not merely at its own module's import, because the whole
    # point of the outbox is that a row is drained by a replica other than the
    # one that enqueued it. Relying on the enqueue path's function-local import
    # means a drain-only replica has never imported the module, so the row hits
    # "unknown handler" and parks with exponential backoff to the one-hour cap
    # — against a caller whose deadline is fifteen minutes.
    register_outbox_handler(RUN_CALLBACK_HANDLER, deliver_run_callback)


# Register at import time so any module that imports
# ``framework.services.outbox_handlers`` wires the handlers before any
# enqueue call can run. The outbox worker and every call site that calls
# ``enqueue_outbox`` do this transitively through the module graph.
register_default_outbox_handlers()


__all__ = [
    "HANDLER_COMPLETE_EXECUTION_PART",
    "HANDLER_ARTIFACT_ACTION_FOLLOW_UP",
    "HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION",
    "HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP",
    "HANDLER_TRIGGER_CHILD_MESSAGE_WAKE",
    "HANDLER_RECORD_LLM_USAGE",
    "HANDLER_RECORD_LLM_REQUEST_SNAPSHOT",
    "HANDLER_RECORD_AGENT_REASONING_SEGMENT",
    "HANDLER_RECORD_AGENT_TEXT_SEGMENT",
    "register_default_outbox_handlers",
]
