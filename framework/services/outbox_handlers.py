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
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.exc import IntegrityError

from framework.logging.enhanced_logger import get_logger
from framework.services.execution_service import ExecutionService
from framework.services.outbox_service import register_outbox_handler

logger = get_logger()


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
        # A retry after a prior successful handler commit collides on the
        # caller-supplied part_id. Treat as already applied so the outbox
        # row can be deleted.
        logger.debug(
            f"record_text_segment idempotent no-op (part_id={payload.get('part_id')!r}): {exc}",
        )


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
        logger.debug(
            f"record_reasoning_segment idempotent no-op (part_id={payload.get('part_id')!r}): {exc}",
        )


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
