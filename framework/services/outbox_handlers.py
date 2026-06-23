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
provider hot path to the tenant database transaction. The handler generates a
stable key only for legacy rows queued before that idempotency field existed,
allowing rolling deploys to drain old outbox work.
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

from datetime import datetime, timezone
import hashlib
import json
from typing import Any

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from framework.database._sqlstate import PG_FOREIGN_KEY_VIOLATION, PG_UNIQUE_VIOLATION, constraint_name, sqlstate
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.services.artifact_service import ARTIFACT_WRITE_ACCESS_LEVEL
from framework.services.execution_service import ExecutionService
from framework.services.outbox_service import register_outbox_handler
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
HANDLER_ARTIFACT_ACTION_FOLLOW_UP = "artifact_action_follow_up"
HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION = "goal_progress_after_artifact_action"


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


def _outbox_datetime(value: Any, field_name: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Outbox {field_name} must be an ISO datetime string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"Outbox {field_name} must be an ISO datetime string") from exc
    return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed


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


def _legacy_usage_event_key(payload: dict[str, Any]) -> str:
    """Build a stable idempotency key for pre-0079 queued usage rows."""
    key_material = {
        "tenant_name": payload.get("tenant_name"),
        "principal_type": payload.get("principal_type"),
        "provider": payload.get("provider"),
        "model_name": payload.get("model_name"),
        "conversation_id": payload.get("conversation_id"),
        "call_id": payload.get("call_id"),
        "duration_ms": payload.get("duration_ms"),
        "success": payload.get("success"),
        "error_type": payload.get("error_type"),
        "tokens": {col: payload.get(col, 0) for col in _LLM_USAGE_TOKEN_COLUMNS},
        "costs": {col: payload.get(col, 0) for col in _LLM_USAGE_COST_COLUMNS},
        "metadata": payload.get("metadata") or {},
    }
    canonical = json.dumps(key_material, sort_keys=True, default=str, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"legacy_llm_usage_{digest}"


async def _validate_artifact_action_user(*, conversation_id: str, user_id: str, action_part_id: str) -> None:
    db = await get_database()
    has_access = await db.verify_conversation_access(
        conversation_id,
        user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
    )
    if not has_access:
        raise PermissionError("Artifact action user cannot access the conversation")

    action_part = await db.get_conversation_part(action_part_id)
    if action_part is None:
        raise ValueError("Artifact action context part was not found")
    if action_part.conversation_id != conversation_id:
        raise ValueError("Artifact action context part does not belong to the conversation")
    if action_part.part_type != "system_event":
        raise ValueError("Artifact action context part must be a system event")
    if action_part.extra_metadata.get("trigger_type") != "artifact_action":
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
            started_at=_outbox_datetime(payload.get("started_at"), "started_at"),
            completed_at=_outbox_datetime(payload.get("completed_at"), "completed_at"),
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
            started_at=_outbox_datetime(payload.get("started_at"), "started_at"),
            completed_at=_outbox_datetime(payload.get("completed_at"), "completed_at"),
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
      ``usage_event_key`` is generated only for old queued rows so a rolling
      deploy can drain them idempotently.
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
        usage_event_key = _legacy_usage_event_key(payload)
        logger.warning(
            "record_llm_usage payload missing usage_event_key; generated legacy compatibility key",
            event="llm_usage.legacy_usage_event_key",
            data={
                "tenant_name": payload.get("tenant_name"),
                "provider": payload.get("provider"),
                "model_name": payload.get("model_name"),
            },
        )

    params: dict[str, Any] = {field: payload[field] for field in _LLM_USAGE_REQUIRED_FIELDS}
    params[_LLM_USAGE_IDEMPOTENCY_FIELD] = usage_event_key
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
        params[col] = int(value) if value is not None else 0
    for col in _LLM_USAGE_COST_COLUMNS:
        value = payload.get(col, 0)
        params[col] = float(value) if value is not None else 0.0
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


async def _artifact_action_follow_up(payload: dict[str, Any]) -> None:
    from framework.artifacts.follow_up import enqueue_artifact_action_follow_up_job

    user_id = require_non_empty_str(payload.get("user_id"), "user_id")
    summary = payload.get("summary")
    if not isinstance(summary, dict):
        raise ValueError("Outbox summary must be a JSON object")

    conversation_id = require_non_empty_str(payload.get("conversation_id"), "conversation_id")
    action_part_id = require_non_empty_str(payload.get("action_part_id"), "action_part_id")
    await _validate_artifact_action_user(
        conversation_id=conversation_id,
        user_id=user_id,
        action_part_id=action_part_id,
    )
    await enqueue_artifact_action_follow_up_job(
        conversation_id=conversation_id,
        user_id=user_id,
        artifact_id=require_non_empty_str(payload.get("artifact_id"), "artifact_id"),
        artifact_type=require_non_empty_str(payload.get("artifact_type"), "artifact_type"),
        label=require_non_empty_str(payload.get("label"), "label"),
        action_name=require_non_empty_str(payload.get("action_name"), "action_name"),
        event_id=require_non_empty_str(payload.get("event_id"), "event_id"),
        action_part_id=action_part_id,
        summary=summary,
        seed_part_id=require_non_empty_str(payload.get("seed_part_id"), "seed_part_id"),
    )


async def _goal_progress_after_artifact_action(payload: dict[str, Any]) -> None:
    from framework.artifacts.follow_up import enqueue_goal_progress_after_artifact_action_job

    user_id = require_non_empty_str(payload.get("user_id"), "user_id")
    conversation_id = require_non_empty_str(payload.get("conversation_id"), "conversation_id")
    action_part_id = require_non_empty_str(payload.get("action_part_id"), "action_part_id")
    await _validate_artifact_action_user(
        conversation_id=conversation_id,
        user_id=user_id,
        action_part_id=action_part_id,
    )
    await enqueue_goal_progress_after_artifact_action_job(
        conversation_id=conversation_id,
        user_id=user_id,
        action_part_id=action_part_id,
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
    register_outbox_handler(HANDLER_ARTIFACT_ACTION_FOLLOW_UP, _artifact_action_follow_up)
    register_outbox_handler(HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION, _goal_progress_after_artifact_action)


# Register at import time so any module that imports
# ``framework.services.outbox_handlers`` wires the handlers before any
# enqueue call can run. The outbox worker and every call site that calls
# ``enqueue_outbox`` do this transitively through the module graph.
register_default_outbox_handlers()


__all__ = [
    "HANDLER_COMPLETE_EXECUTION_PART",
    "HANDLER_ARTIFACT_ACTION_FOLLOW_UP",
    "HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION",
    "HANDLER_RECORD_LLM_USAGE",
    "HANDLER_RECORD_AGENT_REASONING_SEGMENT",
    "HANDLER_RECORD_AGENT_TEXT_SEGMENT",
    "register_default_outbox_handlers",
]
