"""Outbox handler registrations for durable background writes.

Streaming-path handlers (three) cover the writes that ``fire_and_forget``
used to dispatch directly from the hot path: ``complete_execution_part``,
``record_text_segment`` (now writes ``agent_text``), and
``record_reasoning_segment`` (now writes ``agent_reasoning``). The fourth
handler, ``record_llm_usage``, writes one row per LiteLLM call into
``llm_usage_events`` (wired from the LiteLLM writer in a follow-up PR).

Registering every handler here — at import time — keeps the outbox worker
honest: any row it picks up maps to a known handler, and any call site
that enqueues an unknown name fails loudly.

For the streaming-path three, the handler functions are the SAME
``ExecutionService`` methods the original callers invoked. Only the
dispatch shape changed: the synchronous enqueue is the durability commit,
and the background apply is an optimisation for low happy-path latency.

**Idempotency contract.** ``record_text_segment`` / ``record_reasoning_
segment`` payloads carry a caller-supplied ``part_id`` (generated once at
enqueue time). A handler retry — inline-apply crash, worker re-claim
after SIGKILL — collides on that primary key and raises ``IntegrityError``.
We treat the collision as "already applied" and return successfully so the
outbox DELETE runs; at-least-once delivery stays at-most-once per logical
segment. ``complete_execution_part`` is already keyed on the deterministic
tool ``part_id`` and thus naturally idempotent. ``record_llm_usage`` rows
use a DB-generated UUID PK and are append-only, so a retried handler
produces a duplicate row rather than a collision — acceptable for billing
telemetry where exactly-once semantics would require a distributed
transaction we don't want on the hot path.

**Terminal-violation contract.** A ``ForeignKeyViolationError`` means the
``conversations`` row the payload references is gone (test teardown dropped
it, or a crashed stream left orphaned outbox rows). Retrying will never
succeed, so we WARN-log once with context and return so the outbox DELETE
runs. Any other ``IntegrityError`` propagates for retry — the worker's
exponential backoff handles transient faults.
"""

from __future__ import annotations

import json
from typing import Any

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.services.execution_service import ExecutionService
from framework.services.outbox_service import register_outbox_handler

logger = get_logger()


# Postgres SQLSTATE codes we classify explicitly. See
# https://www.postgresql.org/docs/current/errcodes-appendix.html.
_PG_UNIQUE_VIOLATION = "23505"
_PG_FOREIGN_KEY_VIOLATION = "23503"


def _sqlstate(exc: IntegrityError) -> str | None:
    """Extract the Postgres SQLSTATE from a SQLAlchemy IntegrityError.

    Under ``postgresql+asyncpg``, SQLAlchemy's dialect wraps the asyncpg
    exception twice: ``exc.orig`` is the ``AsyncAdapt_asyncpg_dbapi.IntegrityError``
    dialect wrapper, and the raw ``asyncpg.exceptions.ForeignKeyViolationError``
    (or ``UniqueViolationError``) sits at ``exc.orig.__cause__``. Rather than
    chase the wrapper chain with brittle ``isinstance`` checks, pull the
    stable SQLSTATE off whichever layer exposes it — both the dialect
    wrapper and the raw asyncpg exception set ``pgcode`` / ``sqlstate``.
    """
    orig = getattr(exc, "orig", None)
    for candidate in (orig, getattr(orig, "__cause__", None)):
        if candidate is None:
            continue
        code = getattr(candidate, "pgcode", None) or getattr(candidate, "sqlstate", None)
        if isinstance(code, str) and code:
            return code
    return None


def _absorb_integrity_error(exc: IntegrityError, handler: str, payload: dict[str, Any]) -> bool:
    """Classify an IntegrityError and decide whether to swallow it.

    Returns True if the caller should treat the error as terminal-success
    (outbox DELETE runs, no retry). Returns False if the caller should
    re-raise so the worker retries with backoff.
    """
    code = _sqlstate(exc)
    if code == _PG_UNIQUE_VIOLATION:
        # PK collision on caller-supplied part_id — a prior apply already
        # committed this row. Idempotent success.
        logger.debug(f"{handler} idempotent no-op (part_id={payload.get('part_id')!r})")
        return True
    if code == _PG_FOREIGN_KEY_VIOLATION:
        # Referenced conversation row is gone. Retrying can't resurrect it;
        # drop the write so the outbox stops churning. Safe because
        # conversation_parts.conversation_id is ON DELETE CASCADE and tenant
        # DBs are single-writer — no replica lag can manufacture a
        # false-positive FK error.
        logger.warning(
            f"{handler} dropped: referenced conversation "
            f"{payload.get('conversation_id')!r} no longer exists "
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


async def _complete_execution_part(payload: dict[str, Any]) -> None:
    await ExecutionService.complete_execution_part(
        part_id=payload["part_id"],
        output_data=payload.get("output_data"),
        error_info=payload.get("error_info"),
        status=payload.get("status", "completed"),
        seq=payload.get("seq"),
        extra_metadata=payload.get("extra_metadata"),
    )


async def _record_agent_text_segment(payload: dict[str, Any]) -> None:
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
            extra_metadata=payload.get("extra_metadata"),
            part_id=payload.get("part_id"),
            started_at=payload.get("started_at"),
            completed_at=payload.get("completed_at"),
        )
    except IntegrityError as exc:
        if not _absorb_integrity_error(exc, "record_agent_text_segment", payload):
            raise


async def _record_agent_reasoning_segment(payload: dict[str, Any]) -> None:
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
    extra_metadata = dict(payload.get("extra_metadata") or {})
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
            started_at=payload.get("started_at"),
            completed_at=payload.get("completed_at"),
        )
    except IntegrityError as exc:
        if not _absorb_integrity_error(exc, "record_agent_reasoning_segment", payload):
            raise


async def _record_llm_usage(payload: dict[str, Any]) -> None:
    """Insert one row into ``llm_usage_events`` for the current tenant.

    The writer (landing in PR 3) calls ``enqueue_outbox`` once per LiteLLM
    call with the full column set (tokens, per-bucket cost, pricing_version,
    duration, success flag, optional attribution + metadata). This handler
    opens a per-tenant session via ``get_database()`` — which reads the
    request-scoped tenant ContextVar — and issues a thin raw SQL INSERT.

    Design choices:
    - No ORM model. The table is append-only, the writer must be cheap, and
      adding a model would only serve querying (admin UI, PR 4). Keep hot
      path overhead minimal by generating SQL directly.
    - Required attribution fields (``tenant_name``, ``principal_type``,
      ``provider``, ``model_name``, ``pricing_version``) raise ``KeyError``
      on absence. Per engineering rules: no silent defaults for data we
      actually need. A payload that's missing these is a bug in the writer
      and should surface as a handler failure so the outbox retries + logs.
    - ``metadata`` is encoded as JSON text and cast to jsonb at the DB
      boundary — matches the style used for ``persistence_outbox.payload``
      in ``outbox_service.py``. Defaults to empty dict so the NOT NULL
      column always has a valid value.
    """
    missing = [field for field in _LLM_USAGE_REQUIRED_FIELDS if not payload.get(field)]
    if missing:
        raise KeyError(f"record_llm_usage payload missing required fields: {sorted(missing)}")

    params: dict[str, Any] = {field: payload[field] for field in _LLM_USAGE_REQUIRED_FIELDS}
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

    metadata = payload.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise TypeError(f"record_llm_usage payload 'metadata' must be a dict, got {type(metadata).__name__}")
    # json.dumps up front so the driver receives a string we cast to jsonb
    # server-side; binding the dict directly would force SQLAlchemy to
    # infer the column type and can collide with the explicit ``CAST(...
    # AS jsonb)`` in our SQL.
    params["metadata"] = json.dumps(metadata)

    columns = (
        list(_LLM_USAGE_REQUIRED_FIELDS)
        + ["success"]
        + list(_LLM_USAGE_TOKEN_COLUMNS)
        + list(_LLM_USAGE_COST_COLUMNS)
        + list(_LLM_USAGE_OPTIONAL_COLUMNS)
        + ["metadata"]
    )
    # ``metadata`` needs a JSONB cast; the rest are simple binds.
    values_sql = ", ".join(f"CAST(:{col} AS jsonb)" if col == "metadata" else f":{col}" for col in columns)
    sql = f"INSERT INTO llm_usage_events ({', '.join(columns)}) VALUES ({values_sql})"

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


def register_default_outbox_handlers() -> None:
    """Register every handler the streaming path expects at runtime.

    Idempotent via ``register_outbox_handler``'s same-function short-circuit,
    so call this at both import time and in test fixtures without fear.
    """
    register_outbox_handler(HANDLER_COMPLETE_EXECUTION_PART, _complete_execution_part)
    register_outbox_handler(HANDLER_RECORD_AGENT_TEXT_SEGMENT, _record_agent_text_segment)
    register_outbox_handler(HANDLER_RECORD_AGENT_REASONING_SEGMENT, _record_agent_reasoning_segment)
    register_outbox_handler(HANDLER_RECORD_LLM_USAGE, _record_llm_usage)


# Register at import time so any module that imports
# ``framework.services.outbox_handlers`` wires the handlers before any
# enqueue call can run. The outbox worker and every call site that calls
# ``enqueue_outbox`` do this transitively through the module graph.
register_default_outbox_handlers()


__all__ = [
    "HANDLER_COMPLETE_EXECUTION_PART",
    "HANDLER_RECORD_LLM_USAGE",
    "HANDLER_RECORD_AGENT_REASONING_SEGMENT",
    "HANDLER_RECORD_AGENT_TEXT_SEGMENT",
    "register_default_outbox_handlers",
]
