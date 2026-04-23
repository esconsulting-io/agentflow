"""Outbox handler registrations for the streaming durability path.

Three handlers cover the writes that ``fire_and_forget`` used to dispatch
directly from the hot path. Registering them here — at import time —
keeps the outbox worker honest: any row it picks up maps to a known
handler, and any call site that enqueues an unknown name fails loudly.

The handler functions are the SAME ``ExecutionService`` methods the
original callers invoked. Only the dispatch shape changed: the synchronous
enqueue is the durability commit, and the background apply is an
optimisation for low happy-path latency.

**Idempotency contract.** ``record_text_segment`` / ``record_reasoning_
segment`` payloads carry a caller-supplied ``part_id`` (generated once at
enqueue time). A handler retry — inline-apply crash, worker re-claim
after SIGKILL — collides on that primary key and raises ``IntegrityError``.
We treat the collision as "already applied" and return successfully so the
outbox DELETE runs; at-least-once delivery stays at-most-once per logical
segment. ``complete_execution_part`` is already keyed on the deterministic
tool ``part_id`` and thus naturally idempotent.

**Terminal-violation contract.** A ``ForeignKeyViolationError`` means the
``conversations`` row the payload references is gone (test teardown dropped
it, or a crashed stream left orphaned outbox rows). Retrying will never
succeed, so we WARN-log once with context and return so the outbox DELETE
runs. Any other ``IntegrityError`` propagates for retry — the worker's
exponential backoff handles transient faults.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.exc import IntegrityError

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
# "unknown handler" on the new code). Treat these constants as a versioned
# contract.
HANDLER_COMPLETE_EXECUTION_PART = "complete_execution_part"
HANDLER_RECORD_TEXT_SEGMENT = "record_text_segment"
HANDLER_RECORD_REASONING_SEGMENT = "record_reasoning_segment"


async def _complete_execution_part(payload: dict[str, Any]) -> None:
    await ExecutionService.complete_execution_part(
        part_id=payload["part_id"],
        output_data=payload.get("output_data"),
        error_info=payload.get("error_info"),
        status=payload.get("status", "completed"),
        seq=payload.get("seq"),
        extra_metadata=payload.get("extra_metadata"),
    )


async def _record_text_segment(payload: dict[str, Any]) -> None:
    # Defense in depth: empty content would insert a zero-length text row.
    # The agent.py call site already guards on ``turn_result.content`` but
    # the payload could get here via a broken enqueue. Short-circuit.
    if not payload.get("content"):
        return
    try:
        await ExecutionService.record_text_segment(
            conversation_id=payload["conversation_id"],
            call_id=payload["call_id"],
            parent_call_id=payload.get("parent_call_id"),
            root_call_id=payload.get("root_call_id"),
            content=payload["content"],
            seq=payload["seq"],
            extra_metadata=payload.get("extra_metadata"),
            part_id=payload.get("part_id"),
        )
    except IntegrityError as exc:
        if not _absorb_integrity_error(exc, "record_text_segment", payload):
            raise


async def _record_reasoning_segment(payload: dict[str, Any]) -> None:
    # Reasoning segments are text segments with a ``content_type=reasoning``
    # marker. The original helper lived on ``Agent`` and mirrored
    # ``record_text_segment`` one-to-one after computing the seq fallback
    # — replicate that resolution here so the outbox payload is the same
    # shape the original fire-and-forget call used.
    if not payload.get("content"):
        return
    seq = payload.get("seq")
    if seq is None:
        fallback = payload.get("fallback_content_seq")
        seq = max(fallback - 1, 0) if isinstance(fallback, int) else 0
    extra_metadata = dict(payload.get("extra_metadata") or {})
    extra_metadata.setdefault("content_type", "reasoning")
    extra_metadata.setdefault("show_in_timeline", bool(payload.get("parent_call_id")))
    try:
        await ExecutionService.record_text_segment(
            conversation_id=payload["conversation_id"],
            call_id=payload["call_id"],
            parent_call_id=payload.get("parent_call_id"),
            root_call_id=payload.get("root_call_id"),
            content=payload["content"],
            seq=seq,
            extra_metadata=extra_metadata,
            part_id=payload.get("part_id"),
        )
    except IntegrityError as exc:
        if not _absorb_integrity_error(exc, "record_reasoning_segment", payload):
            raise


def register_default_outbox_handlers() -> None:
    """Register every handler the streaming path expects at runtime.

    Idempotent via ``register_outbox_handler``'s same-function short-circuit,
    so call this at both import time and in test fixtures without fear.
    """
    register_outbox_handler(HANDLER_COMPLETE_EXECUTION_PART, _complete_execution_part)
    register_outbox_handler(HANDLER_RECORD_TEXT_SEGMENT, _record_text_segment)
    register_outbox_handler(HANDLER_RECORD_REASONING_SEGMENT, _record_reasoning_segment)


# Register at import time so any module that imports
# ``framework.services.outbox_handlers`` wires the handlers before any
# enqueue call can run. The outbox worker and every call site that calls
# ``enqueue_outbox`` do this transitively through the module graph.
register_default_outbox_handlers()


__all__ = [
    "HANDLER_COMPLETE_EXECUTION_PART",
    "HANDLER_RECORD_REASONING_SEGMENT",
    "HANDLER_RECORD_TEXT_SEGMENT",
    "register_default_outbox_handlers",
]
