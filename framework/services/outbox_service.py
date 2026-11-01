"""Persistence outbox: durable retries for hot-path writes.

Problem being solved
--------------------

Three streaming-path writes are dispatched via ``fire_and_forget`` today:
``ExecutionService.complete_execution_part``, and the pre-tool
``record_agent_text_segment`` / ``record_agent_reasoning_segment`` calls in
``Agent._do``. They all queue through ``drain_background_tasks`` on
graceful shutdown, but an OOM, SIGKILL, or ALB-timeout mid-stream drops
them — leaving conversations with an in-memory "tool finished" view
alongside a persistent "tool still running" row (or streamed text the
user saw that never reached ``conversation_parts``).

Contract
--------

Callers replace ``fire_and_forget(some_write(...))`` with
``enqueue_outbox(handler_name, payload)``. The enqueue is synchronous:
once it returns, the intent to write is durable. A background worker
(``framework.workers.outbox_worker``) polls the table, applies each
row's registered handler, and deletes the row on success. Handler
failure bumps ``attempts`` and backs off exponentially.

Handlers are registered at import time via
``register_outbox_handler(name, fn)``. ``fn`` must be an async callable
taking the stored payload dict and performing the write.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import contextlib
from dataclasses import dataclass
from inspect import Parameter, signature
import json
import time
from typing import Any
import uuid

import sqlalchemy as sa

from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.database.connection import get_database
from framework.database.nul_characters import log_nul_characters_replaced, replace_nul_characters
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_histogram
from framework.utils.async_tasks import fire_and_forget

logger = get_logger()


@dataclass(frozen=True)
class OutboxPostCommit:
    """An optional low-latency action backed by a side effect committed by the handler."""

    callback: Callable[[], Awaitable[None]]
    description: str


class TerminalOutboxError(RuntimeError):
    """A durable intent is permanently invalid and must remain parked for operators."""


OutboxHandler = Callable[..., Awaitable[OutboxPostCommit | None]]

# Registry populated at import time. Single-process — each worker / request
# handler imports the handler modules at startup so every replica agrees on
# which handler names are valid.
_handlers: dict[str, OutboxHandler] = {}
_LLM_USAGE_HANDLER = "record_llm_usage"


# Cap on backoff. One hour matches "if it's broken this long, an operator
# should already be paging and investigating".
_BACKOFF_CAP_SECONDS = 3600
# Cap on last_error length so a pathological stack trace can't bloat the
# row past sensible JSONB limits.
_LAST_ERROR_MAX_CHARS = 1000
_LLM_USAGE_CLAIM_LEASE_SECONDS = 60


def register_outbox_handler(name: str, handler: OutboxHandler) -> None:
    """Register an async handler for outbox rows with ``handler_name == name``.

    Idempotent for the same ``(name, handler)`` pair — re-registering the
    same function is a no-op, which keeps test fixtures honest under
    repeated imports. Registering a *different* function for an existing
    name raises, because silent override would let a refactor regress
    durability for already-enqueued rows.
    """
    existing = _handlers.get(name)
    if existing is not None and existing is not handler:
        raise ValueError(
            f"Outbox handler {name!r} already registered with a different function. "
            "Pick a distinct name or update the existing callers."
        )
    _handlers[name] = handler


def get_registered_handlers() -> dict[str, OutboxHandler]:
    """Expose the current registry — useful for tests and inspection."""
    return dict(_handlers)


def _handler_accepts_session(handler: OutboxHandler) -> bool:
    try:
        sig = signature(handler)
    except (TypeError, ValueError):
        return False
    for name, param in sig.parameters.items():
        if param.kind == Parameter.VAR_KEYWORD:
            return True
        if name == "session" and param.kind in (Parameter.KEYWORD_ONLY, Parameter.POSITIONAL_OR_KEYWORD):
            return True
    return False


async def _invoke_handler(
    handler: OutboxHandler,
    payload: dict[str, Any],
    *,
    session: Any,
) -> OutboxPostCommit | None:
    if _handler_accepts_session(handler):
        return await handler(payload, session=session)
    return await handler(payload)


async def _apply_llm_usage_with_lease(
    session: Any,
    *,
    row_id: Any,
    prev_attempts: int,
    handler: OutboxHandler,
    payload: dict[str, Any],
    source: str,
) -> bool:
    """Run provider reconciliation outside the row-lock transaction."""
    claim_token = f"llm-usage-claim:{uuid.uuid4()}"
    await session.execute(
        sa.text(
            """
            UPDATE persistence_outbox
            SET next_retry_at = NOW() + make_interval(secs => :lease_seconds),
                last_error = :claim_token
            WHERE id = :id
            """
        ),
        {
            "id": row_id,
            "lease_seconds": _LLM_USAGE_CLAIM_LEASE_SECONDS,
            "claim_token": claim_token,
        },
    )
    await session.commit()

    try:
        post_commit = await _invoke_handler(handler, payload, session=None)
    except TerminalOutboxError as exc:
        attempts = prev_attempts + 1
        await session.execute(
            sa.text(
                """
                UPDATE persistence_outbox
                SET attempts = :attempts,
                    last_error = :error,
                    next_retry_at = 'infinity'::timestamptz
                WHERE id = :id AND last_error = :claim_token
                """
            ),
            {
                "attempts": attempts,
                "error": f"terminal: {exc}"[:_LAST_ERROR_MAX_CHARS],
                "id": row_id,
                "claim_token": claim_token,
            },
        )
        await session.commit()
        logger.error(
            "Outbox LLM-usage apply reached a terminal failure; row parked for operator action",
            event="outbox.llm_usage.terminal_failure",
            data={"source": source, "row_id": row_id, "attempts": attempts, "error": str(exc)},
        )
        return False
    except Exception as exc:  # noqa: BLE001 - durable row owns retry policy.
        attempts = prev_attempts + 1
        backoff = min(2**attempts, _BACKOFF_CAP_SECONDS)
        await session.execute(
            sa.text(
                """
                UPDATE persistence_outbox
                SET attempts = :attempts,
                    last_error = :error,
                    next_retry_at = NOW() + make_interval(secs => :backoff)
                WHERE id = :id AND last_error = :claim_token
                """
            ),
            {
                "attempts": attempts,
                "error": str(exc)[:_LAST_ERROR_MAX_CHARS],
                "backoff": backoff,
                "id": row_id,
                "claim_token": claim_token,
            },
        )
        await session.commit()
        logger.warning(
            "Outbox LLM-usage apply failed; worker will retry",
            event="outbox.llm_usage.handler_failed",
            data={
                "source": source,
                "row_id": row_id,
                "attempts": attempts,
                "error": str(exc),
                "usage_event_key": payload.get("usage_event_key"),
                "usage_event_digest": payload.get("usage_event_digest"),
            },
        )
        return False

    deleted = await session.execute(
        sa.text("DELETE FROM persistence_outbox WHERE id = :id AND last_error = :claim_token RETURNING id"),
        {"id": row_id, "claim_token": claim_token},
    )
    owns_claim = deleted.scalar_one_or_none() is not None
    await session.commit()
    if owns_claim:
        _schedule_post_commit(post_commit)
    return owns_claim


def _schedule_post_commit(action: OutboxPostCommit | None) -> None:
    if action is None:
        return
    fire_and_forget(action.callback(), description=action.description)


def _handler_transaction_scope(session: Any) -> Any:
    begin_nested = getattr(session, "begin_nested", None)
    if callable(begin_nested):
        return begin_nested()
    return contextlib.nullcontext()


async def enqueue_outbox(
    handler_name: str,
    payload: dict[str, Any],
    *,
    apply_inline: bool = True,
) -> str:
    """Persist the intent to run ``handler_name(payload)`` and return the row id.

    Durability: the INSERT commits synchronously, so by the time this
    returns the write is guaranteed to survive a process crash.

    Happy-path latency: by default the caller also kicks off an inline
    apply via ``fire_and_forget``. Most handlers keep a row-level lock
    (``FOR UPDATE SKIP LOCKED``) while running, then delete the row in the
    same transaction. LLM usage reconciliation instead commits a bounded
    lease before provider I/O so a slow billing receipt cannot hold a
    database lock; its idempotent accounting insert makes lease recovery
    safe after process failure.

    Set ``apply_inline=False`` for tests or paths that want to defer
    application to the worker (useful for failure-injection tests).

    ``handler_name`` must already be registered; otherwise we fail loudly
    at enqueue time rather than silently accumulate orphaned rows. The
    payload must be JSON-serializable.
    """
    enqueue_started = time.perf_counter()
    db = await get_database()
    async with db.async_session_factory() as session:
        outbox_id = await enqueue_outbox_in_session(session, handler_name, payload)
        await session.commit()
    safe_histogram(
        "outbox.enqueue.duration_ms",
        (time.perf_counter() - enqueue_started) * 1000.0,
        tags=[f"handler:{handler_name}"],
    )

    if apply_inline:
        schedule_outbox_apply(outbox_id, handler_name, payload)

    return outbox_id


async def enqueue_outbox_in_session(session: Any, handler_name: str, payload: dict[str, Any]) -> str:
    """Insert an outbox row using the caller's transaction."""
    if handler_name not in _handlers:
        raise ValueError(f"Unknown outbox handler {handler_name!r}. Registered handlers: {sorted(_handlers)}")

    usage_columns = ""
    usage_values = ""
    usage_params: dict[str, Any] = {}
    conflict_sql = ""
    if handler_name == _LLM_USAGE_HANDLER:
        usage_event = LlmUsageOutboxPayload.decode(payload)
        payload = usage_event.to_payload()
        usage_params = usage_event.indexed_column_projection()
        usage_columns = (
            ", usage_event_key, usage_tenant_name, usage_user_id, usage_principal_type, "
            "usage_created_at, usage_total_cost_usd, usage_budget_period_start, "
            "usage_budget_subject_key, usage_attribution_subject_key, "
            "usage_budget_operation_id, usage_budget_event_key"
        )
        usage_values = (
            ", :usage_event_key, :usage_tenant_name, :usage_user_id, :usage_principal_type, "
            ":usage_created_at, :usage_total_cost_usd, :usage_budget_period_start, "
            ":usage_budget_subject_key, :usage_attribution_subject_key, "
            ":usage_budget_operation_id, :usage_budget_event_key"
        )
        conflict_sql = (
            " ON CONFLICT (handler, usage_tenant_name, usage_event_key) "
            "WHERE handler = 'record_llm_usage' AND usage_event_key IS NOT NULL DO NOTHING"
        )
    # Tool results and model text ride in these payloads; jsonb rejects NUL.
    payload, nul_count = replace_nul_characters(payload)
    if nul_count:
        log_nul_characters_replaced(table="persistence_outbox", identity=f"handler={handler_name}", count=nul_count)
    payload_json = json.dumps(payload)
    row = await session.execute(
        sa.text(
            "INSERT INTO persistence_outbox (handler, payload"
            f"{usage_columns}) VALUES (:handler, CAST(:payload AS jsonb)"
            f"{usage_values}){conflict_sql} RETURNING id"
        ),
        {"handler": handler_name, "payload": payload_json, **usage_params},
    )
    if handler_name != _LLM_USAGE_HANDLER:
        return str(row.scalar_one())
    inserted_id = row.scalar_one_or_none()
    if inserted_id is not None:
        return str(inserted_id)
    existing = await session.execute(
        sa.text(
            "SELECT id, payload = CAST(:payload AS jsonb) AS payload_matches FROM persistence_outbox "
            "WHERE handler = :handler AND usage_tenant_name = :usage_tenant_name "
            "AND usage_event_key = :usage_event_key "
            "ORDER BY created_at ASC LIMIT 1"
        ),
        {
            "handler": handler_name,
            "usage_tenant_name": usage_params["usage_tenant_name"],
            "usage_event_key": usage_params["usage_event_key"],
            "payload": payload_json,
        },
    )
    existing_row = existing.mappings().one_or_none()
    if existing_row is None:
        durable_event = await session.execute(
            sa.text(
                "SELECT usage_event_digest FROM llm_usage_events "
                "WHERE tenant_name = :usage_tenant_name AND usage_event_key = :usage_event_key"
            ),
            {
                "usage_tenant_name": usage_params["usage_tenant_name"],
                "usage_event_key": usage_params["usage_event_key"],
            },
        )
        durable_event_row = durable_event.mappings().one_or_none()
        if durable_event_row is None:
            raise RuntimeError(
                "record_llm_usage enqueue is indeterminate after an outbox conflict: "
                f"durable usage event is missing for usage_event_key={usage_params['usage_event_key']!r}"
            )
        if durable_event_row["usage_event_digest"] != usage_event.usage_event_digest:
            raise ValueError(
                f"Conflicting record_llm_usage payload for durable usage_event_key={usage_params['usage_event_key']!r}"
            )
        logger.info(
            "record_llm_usage conflict row drained with identical durable event",
            event="outbox.record_llm_usage.identical_durable_event",
            data={
                "usage_event_key": usage_params["usage_event_key"],
                "usage_tenant_name": usage_params["usage_tenant_name"],
            },
        )
        return str(uuid.uuid4())
    if not existing_row["payload_matches"]:
        raise ValueError(
            f"Conflicting record_llm_usage payload for existing usage_event_key={usage_params['usage_event_key']!r}"
        )
    return str(existing_row["id"])


def schedule_outbox_apply(outbox_id: str, handler_name: str, payload: dict[str, Any]) -> None:
    """Apply an already-committed outbox row on the happy path."""
    if handler_name not in _handlers:
        raise ValueError(f"Unknown outbox handler {handler_name!r}. Registered handlers: {sorted(_handlers)}")

    # Happy-path optimisation: apply the row immediately. The
    # ``fire_and_forget`` task inherits the current tenant / request
    # context (Python 3.11+ ``asyncio.create_task`` copies
    # contextvars), so the apply runs under the right tenant DB.
    fire_and_forget(
        _apply_with_claim(outbox_id, handler_name, payload),
        description=f"outbox.apply_inline[{handler_name}]",
    )


async def enqueue_outbox_and_apply(handler_name: str, payload: dict[str, Any]) -> str:
    """Enqueue a durable outbox row and apply it before returning.

    Same crash-durability as ``enqueue_outbox`` (the INSERT commits
    synchronously), but the apply is awaited rather than fire-and-forget so
    the target row is present when the caller's next write reads it. Used by
    the streaming begin: the assistant row must exist in-process before the
    terminal checkpoint UPDATEs it, while staying recoverable after a hard
    kill between enqueue and apply.
    """
    outbox_id = await enqueue_outbox(handler_name, payload, apply_inline=False)
    await _apply_with_claim(outbox_id, handler_name, payload)
    return outbox_id


async def _apply_with_claim(outbox_id: str, handler_name: str, payload: dict[str, Any]) -> None:
    """Claim an outbox row, run its handler, delete on success.

    Uses ``FOR UPDATE SKIP LOCKED`` to coordinate with the background
    worker — whoever locks the row first wins; the other side sees no
    row and skips. On handler failure, the row is parked with the same
    exponential-backoff schedule the worker uses, so a transient error
    doesn't permanently lose the write.

    Exceptions here are swallowed: this runs inside ``fire_and_forget``
    and raising would surface in the task-done logger without adding
    information. The row is already durable; the worker will retry.
    """
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            claim = await session.execute(
                sa.text(
                    "SELECT id, attempts FROM persistence_outbox WHERE id = CAST(:id AS uuid) FOR UPDATE SKIP LOCKED"
                ),
                {"id": outbox_id},
            )
            row = claim.mappings().first()
            if row is None:
                # Worker beat us to it or the row was already deleted.
                return

            handler = _handlers.get(handler_name)
            if handler is None:
                # Unknown handler — rolling-deploy window where an older
                # replica sees rows enqueued by a newer replica. Exponential
                # backoff tracks the deploy wall-clock instead of parking
                # every row for the full hour cap; persistent unknowns
                # (name rolled back) still hit the cap after ~11 retries.
                await _park_and_commit(
                    session,
                    row_id=row["id"],
                    prev_attempts=int(row["attempts"]),
                    error=f"unknown handler {handler_name!r}",
                )
                return

            row_id = row["id"]
            prev_attempts = int(row["attempts"])

            if handler_name == _LLM_USAGE_HANDLER:
                await _apply_llm_usage_with_lease(
                    session,
                    row_id=row_id,
                    prev_attempts=prev_attempts,
                    handler=handler,
                    payload=payload,
                    source="inline",
                )
                return

            try:
                async with _handler_transaction_scope(session):
                    post_commit = await _invoke_handler(handler, payload, session=session)
            except TerminalOutboxError as exc:
                attempts = await _park_terminal_and_commit(
                    session,
                    row_id=row_id,
                    prev_attempts=prev_attempts,
                    error=str(exc),
                )
                logger.error(
                    "Outbox inline-apply reached a terminal failure; row parked for operator action",
                    event="outbox.inline_apply.terminal_failure",
                    data={
                        "handler_name": handler_name,
                        "row_id": row_id,
                        "attempts": attempts,
                        "error": str(exc),
                    },
                )
                return
            except Exception as exc:  # noqa: BLE001 — handler failures must not escape fire_and_forget
                attempts = await _park_and_commit(
                    session,
                    row_id=row_id,
                    prev_attempts=prev_attempts,
                    error=str(exc),
                )
                logger.warning(
                    "Outbox inline-apply handler failed; worker will retry",
                    event="outbox.inline_apply.handler_failed",
                    data={
                        "handler_name": handler_name,
                        "row_id": row_id,
                        "attempts": attempts,
                        "error": str(exc),
                    },
                )
                return

            try:
                await session.execute(
                    sa.text("DELETE FROM persistence_outbox WHERE id = :id"),
                    {"id": row_id},
                )
                await session.commit()
                _schedule_post_commit(post_commit)
            except Exception as exc:  # noqa: BLE001 — row remains durable when delete/commit fails
                logger.warning(
                    "Outbox inline-apply handler succeeded but row release failed; worker will retry",
                    event="outbox.inline_apply.release_failed",
                    data={
                        "handler_name": handler_name,
                        "row_id": row_id,
                        "error": str(exc),
                    },
                )
    except Exception as exc:  # noqa: BLE001
        logger.error(
            f"Outbox inline-apply for {handler_name!r} errored out of band: {exc}",
            exc_info=True,
        )


async def drain_outbox(limit: int = 50) -> int:
    """Apply a batch of pending outbox rows in the current tenant context.

    Returns the number of rows successfully applied. Rows whose handlers
    raise stay in the table with ``attempts`` incremented and
    ``next_retry_at`` pushed out via exponential backoff, so a transient
    DB hiccup doesn't permanently lose the write.

    Each row is claimed, applied, and deleted/parked in its own transaction so
    a failure on row N can't roll back the DELETEs for rows 1..N-1. Session-
    aware handlers run their side effects inside the row transaction, except
    LLM usage reconciliation: it commits a bounded claim lease, performs
    provider I/O without an outbox transaction, and conditionally releases the
    claimed row. Legacy handlers still run without a session argument.

    ``FOR UPDATE SKIP LOCKED`` lets multiple workers drain concurrently
    without double-processing; rows in flight on one worker are invisible
    to the others for the transaction lifetime.
    """
    db = await get_database()
    processed = 0
    # Iterate up to ``limit`` rows total, not just successes. Unknown-handler,
    # malformed-payload, and handler-failure rows all park + commit here and
    # would otherwise let a queue full of failing rows churn thousands of
    # DB round-trips in a single call (one per row) — defeating ``limit``'s
    # purpose as a back-pressure knob. ``processed`` still reflects
    # successful applies so callers can tell if any forward progress
    # happened this tick.
    iterations = 0
    while iterations < limit:
        iterations += 1
        async with db.async_session_factory() as session:
            claim_result = await session.execute(
                sa.text(
                    """
                    SELECT id, handler, payload, attempts
                    FROM persistence_outbox
                    WHERE next_retry_at <= NOW()
                    ORDER BY next_retry_at ASC
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                    """
                ),
            )
            row = claim_result.mappings().first()
            if row is None:
                break

            handler_name = row["handler"]
            handler = _handlers.get(handler_name)
            if handler is None:
                # Rolling-deploy case: older replica sees a newer handler's
                # rows. Exponential schedule covers normal deploys in a
                # few cycles while still capping at 1h for persistent
                # rename/rollback (operator sees via ``ORDER BY attempts``).
                await _park_and_commit(
                    session,
                    row_id=row["id"],
                    prev_attempts=int(row["attempts"]),
                    error=f"unknown handler {handler_name!r}",
                )
                continue

            try:
                payload = _coerce_payload(row["payload"])
            except Exception as exc:  # noqa: BLE001 — bad payload shape is a poison pill
                # No retry will help a malformed payload — park at cap so it
                # doesn't block every poll cycle. ``exponential=False`` keeps
                # the backoff at the ceiling regardless of attempts.
                await _park_and_commit(
                    session,
                    row_id=row["id"],
                    prev_attempts=int(row["attempts"]),
                    error=f"payload decode failed: {exc}",
                    exponential=False,
                )
                logger.warning(f"Outbox payload for {handler_name!r} row {row['id']} is malformed; parked: {exc}")
                continue

            if handler_name == _LLM_USAGE_HANDLER:
                if await _apply_llm_usage_with_lease(
                    session,
                    row_id=row["id"],
                    prev_attempts=int(row["attempts"]),
                    handler=handler,
                    payload=payload,
                    source="worker",
                ):
                    processed += 1
                continue

            try:
                async with session.begin_nested():
                    post_commit = await _invoke_handler(handler, payload, session=session)
            except TerminalOutboxError as exc:
                attempts = await _park_terminal_and_commit(
                    session,
                    row_id=row["id"],
                    prev_attempts=int(row["attempts"]),
                    error=str(exc),
                )
                logger.error(
                    f"Outbox handler {handler_name!r} reached terminal failure on attempt {attempts}; "
                    f"parked for operator action: {exc}"
                )
                continue
            except Exception as exc:  # noqa: BLE001 — handler failures MUST NOT raise to the worker loop
                attempts = await _park_and_commit(
                    session,
                    row_id=row["id"],
                    prev_attempts=int(row["attempts"]),
                    error=str(exc),
                )
                logger.warning(f"Outbox handler {handler_name!r} failed on attempt {attempts}; will retry: {exc}")
                continue

            # Success — delete the row so the table stays bounded.
            # Commit per-row so a batch-level commit failure can't roll
            # back DELETEs for rows whose handlers already persisted.
            await session.execute(
                sa.text("DELETE FROM persistence_outbox WHERE id = :id"),
                {"id": row["id"]},
            )
            await session.commit()
            _schedule_post_commit(post_commit)
            processed += 1

    return processed


async def get_outbox_queue_depth() -> dict[str, Any]:
    """Return claimable and terminal persistence-outbox depth."""
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT COUNT(*) FILTER (WHERE next_retry_at <= NOW()) AS pending,
                       MIN(next_retry_at) FILTER (WHERE next_retry_at <= NOW()) AS oldest_pending_at,
                       COUNT(*) FILTER (
                           WHERE next_retry_at = 'infinity'::timestamptz
                       ) AS terminal,
                       COUNT(*) FILTER (
                           WHERE handler = 'provider_dispatch_attempt'
                             AND payload->>'phase' = 'dispatchable'
                       ) AS dispatched_provider_attempts
                FROM persistence_outbox
                """
            )
        )
        row = result.mappings().one()
        return {
            "pending": int(row["pending"] or 0),
            "oldest_pending_at": row["oldest_pending_at"],
            "terminal": int(row["terminal"] or 0),
            # Requests the provider may already have billed whose outcome has
            # not come back yet. A non-transient count is unsettled spend.
            "dispatched_provider_attempts": int(row["dispatched_provider_attempts"] or 0),
        }


def _coerce_payload(raw: Any) -> dict[str, Any]:
    """SQLAlchemy returns JSONB as a dict already in most configs, but some
    drivers/paths surface it as a string. Accept both."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        return json.loads(raw)
    raise ValueError(f"Unexpected outbox payload type: {type(raw).__name__}")


async def _park_and_commit(
    session: Any,
    *,
    row_id: Any,
    prev_attempts: int,
    error: str,
    exponential: bool = True,
) -> int:
    """Park a row with error + commit. Returns the new ``attempts`` value.

    Two backoff schedules:
    - ``exponential=True`` (default): ``min(2**attempts, cap)`` — used for
      transient failures (handler raised, unknown-handler during rolling
      deploy). Fast initial retry, eventual hour-long cap.
    - ``exponential=False``: always the cap. Used for poison-pill states
      (malformed payload) where no amount of retry will help — we park at
      the ceiling so it doesn't churn the queue on every poll.

    Centralises the ``attempts+1`` / backoff formula / park + commit
    boilerplate that the ``_apply_with_claim`` and ``drain_outbox`` error
    branches all repeat.
    """
    attempts = prev_attempts + 1
    backoff = min(2**attempts, _BACKOFF_CAP_SECONDS) if exponential else _BACKOFF_CAP_SECONDS
    await _park_row_with_error(
        session,
        row_id=row_id,
        attempts=attempts,
        error=error,
        backoff_seconds=backoff,
    )
    await session.commit()
    return attempts


async def _park_terminal_and_commit(
    session: Any,
    *,
    row_id: Any,
    prev_attempts: int,
    error: str,
) -> int:
    attempts = prev_attempts + 1
    await session.execute(
        sa.text(
            """
            UPDATE persistence_outbox
            SET attempts = :attempts,
                last_error = :error,
                next_retry_at = 'infinity'::timestamptz
            WHERE id = :id
            """
        ),
        {
            "attempts": attempts,
            "error": f"terminal: {error}"[:_LAST_ERROR_MAX_CHARS],
            "id": row_id,
        },
    )
    await session.commit()
    return attempts


async def _park_row_with_error(
    session: Any,
    *,
    row_id: Any,
    attempts: int,
    error: str,
    backoff_seconds: int,
) -> None:
    """Bump attempts, record the error, and push next_retry_at out."""
    await session.execute(
        sa.text(
            """
            UPDATE persistence_outbox
            SET attempts = :attempts,
                last_error = :error,
                next_retry_at = NOW() + make_interval(secs => :backoff)
            WHERE id = :id
            """
        ),
        {
            "attempts": attempts,
            "error": error[:_LAST_ERROR_MAX_CHARS],
            "backoff": backoff_seconds,
            "id": row_id,
        },
    )


__all__ = [
    "OutboxHandler",
    "OutboxPostCommit",
    "drain_outbox",
    "enqueue_outbox",
    "enqueue_outbox_and_apply",
    "enqueue_outbox_in_session",
    "get_outbox_queue_depth",
    "get_registered_handlers",
    "register_outbox_handler",
    "schedule_outbox_apply",
]
