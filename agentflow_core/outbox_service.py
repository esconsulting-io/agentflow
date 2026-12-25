"""Persist execution, transcript, accounting, wake and callback intents for at-least-once delivery.

Handler budgets, replay authority and operator recovery are described in docs/async-execution.md.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
import contextlib
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from inspect import Parameter, signature
import json
import time
from typing import TYPE_CHECKING, Any, Literal, TypedDict
import uuid

import sqlalchemy as sa

from agentflow_core.database.connection import get_database
from agentflow_core.database.job_control.root_turn_authority import current_root_turn
from agentflow_core.database.nul_characters import log_nul_characters_replaced, replace_nul_characters
from agentflow_core.database.outbox_contract import (
    HANDLER_RECORD_LLM_REQUEST_SNAPSHOT,
    TerminalOutboxError,
    protected_outbox_target,
)
from agentflow_core.database.queue_claim import skip_locked_claim
from agentflow_core.database.response_write_fences import (
    WriterIssuer,
    capture_current_writer_in_session,
    guard_saved_writer_in_session,
    register_writer_intent_in_session,
    release_writer_intent_in_session,
)
from agentflow_core.execution_contract import (
    HANDLER_COMPLETE_EXECUTION_PART,
    HANDLER_RECORD_AGENT_REASONING_SEGMENT,
    HANDLER_RECORD_AGENT_TEXT_SEGMENT,
    RootTurnAuthorityLost,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_histogram, safe_increment
from agentflow_core.security.redaction import redact_text
from agentflow_core.usage_contracts.llm_usage_outbox import LlmUsageOutboxPayload
from agentflow_core.utils.async_tasks import fire_and_forget
from agentflow_core.utils.canonical_json import canonical_json_bytes
from agentflow_core.utils.db_session import per_item_transactions, session_scope, write_scope
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()


@dataclass(frozen=True)
class OutboxPostCommit:
    """An optional low-latency action backed by a side effect committed by the handler."""

    callback: Callable[[], Coroutine[Any, Any, None]]
    description: str


OutboxHandler = Callable[..., Awaitable[OutboxPostCommit | None]]

# Registry populated at import time. Single-process — each worker / request
# handler imports the handler modules at startup so every replica agrees on
# which handler names are valid.
# allow[ASYNC-3/module-global-state:import-time-registry]: filled by register_outbox_handlers at startup
_handlers: dict[str, OutboxHandler] = {}
_LLM_USAGE_HANDLER = "record_llm_usage"


# Cap on backoff. One hour matches "if it's broken this long, an operator
# should already be paging and investigating".
_BACKOFF_CAP_SECONDS = 3600
# Cap on last_error length so a pathological stack trace can't bloat the
# row past sensible JSONB limits.
_LAST_ERROR_MAX_CHARS = 1000
_LLM_USAGE_CLAIM_LEASE_SECONDS = 60


@dataclass(frozen=True)
class OutboxRetryPolicy:
    max_attempts: int = 8
    operator_retry: bool = False

    def __post_init__(self) -> None:
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 2147483647:
            raise ValueError("Outbox max_attempts must be a positive 32-bit integer")
        if type(self.operator_retry) is not bool:
            raise ValueError("Outbox operator_retry must be a boolean")


# allow[ASYNC-3/module-global-state:import-time-registry]: filled by register_outbox_handlers at startup
_retry_policies: dict[str, OutboxRetryPolicy] = {}


def get_outbox_retry_policy(name: str) -> OutboxRetryPolicy:
    return _retry_policies.get(name, OutboxRetryPolicy())


def register_outbox_handler(
    name: str, handler: OutboxHandler, *, retry_policy: OutboxRetryPolicy | None = None
) -> None:
    """Register an async handler for outbox rows with ``handler_name == name``.

    Idempotent for the same ``(name, handler)`` pair — re-registering the
    same function is a no-op, which keeps test fixtures honest under
    repeated imports. Registering a *different* function for an existing
    name raises, because silent override would let a refactor regress
    durability for already-enqueued rows.
    """
    if retry_policy is not None and not isinstance(retry_policy, OutboxRetryPolicy):
        raise TypeError("retry_policy must be an OutboxRetryPolicy")
    existing = _handlers.get(name)
    if existing is not None and existing is not handler:
        raise ValueError(
            f"Outbox handler {name!r} already registered with a different function. "
            "Pick a distinct name or update the existing callers."
        )
    if existing is not None and retry_policy is not None and get_outbox_retry_policy(name) != retry_policy:
        raise ValueError(f"Outbox handler {name!r} already registered with another retry policy")
    if existing is None:
        _retry_policies[name] = retry_policy or OutboxRetryPolicy()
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


def _protected_target(handler_name: str, payload: dict[str, Any]):
    return protected_outbox_target(handler_name, payload)


def _decode_writer_intent(handler_name: str, payload: dict[str, Any]):
    if not ({"version", "writer", "intent"} & payload.keys()):
        try:
            target = _protected_target(handler_name, payload)
        except (TypeError, ValueError) as exc:
            raise TerminalOutboxError("Protected outbox target is malformed or missing") from exc
        if target is None:
            return payload, None, None
        raise TerminalOutboxError("Legacy protected outbox intent has no persisted writer issuer")
    # Only the owning four handlers use an envelope. Other handlers keep their
    # established payloads, including unrelated fields named version/intent.
    if handler_name not in {
        HANDLER_COMPLETE_EXECUTION_PART,
        HANDLER_RECORD_AGENT_TEXT_SEGMENT,
        HANDLER_RECORD_AGENT_REASONING_SEGMENT,
        HANDLER_RECORD_LLM_REQUEST_SNAPSHOT,
    }:
        return payload, None, None
    if (
        set(payload) != {"version", "writer", "intent"}
        or type(payload["version"]) is not int
        or payload["version"] != 1
        or not isinstance(payload["intent"], dict)
    ):
        raise TerminalOutboxError("Protected outbox envelope is malformed or unsupported")
    try:
        issuer = WriterIssuer.from_payload(payload["writer"])
        target = _protected_target(handler_name, payload["intent"])
        if target is None:
            raise ValueError("An independent intent cannot claim a conversation writer")
    except (TypeError, ValueError) as exc:
        raise TerminalOutboxError("Protected outbox issuer or target is malformed") from exc
    return payload["intent"], issuer, target


async def _lease_llm_usage_hint(
    hint: Any, session: AsyncSession
) -> tuple[OutboxHandler, dict[str, Any], Any, int, uuid.UUID] | None:
    """Claim an LLM-usage row under a lease that ``per_item_transactions`` commits before any remote work starts.

    Returns ``(handler, payload, row_id, prev_attempts, claim_token)``; ``None`` once the row is parked or taken.
    """
    decoded = await _decode_hint(session, hint)
    if decoded is None:
        return None
    handler, payload, _issuer, _target = decoded
    # Numeric/provider accounting has its own lease and does remote work
    # outside the outbox lock; it never receives a conversation writer grant.
    row = await _claim_matching_hint(session, hint)
    if row is None:
        return None
    claim_token = uuid.uuid4()
    await session.execute(
        sa.text(
            """
            UPDATE persistence_outbox
            SET next_retry_at = NOW() + make_interval(secs => :lease_seconds),
                state = 'claimed',
                claim_token = :claim_token,
                claimed_at = NOW()
            WHERE id = :id
            """
        ),
        {
            "id": row["id"],
            "lease_seconds": _LLM_USAGE_CLAIM_LEASE_SECONDS,
            "claim_token": claim_token,
        },
    )
    return handler, payload, row["id"], int(row["attempts"]), claim_token


async def _park_llm_usage_claim(
    db: Any,
    *,
    row_id: Any,
    claim_token: uuid.UUID,
    attempts: int,
    error: str,
    reason: str | None,
    session: AsyncSession | None = None,
) -> bool:
    """Release a failed LLM-usage claim for retry or operator review; ``False`` when the claim was lost."""
    async with write_scope(db, session) as write_session:
        parked = await write_session.execute(
            sa.text("""
            UPDATE persistence_outbox SET attempts=:attempts,last_error=:error,
                state=:state,claim_token=NULL,claimed_at=NULL,
                next_retry_at=CASE WHEN :terminal THEN 'infinity'::timestamptz
                    ELSE now()+make_interval(secs=>:backoff) END
            WHERE id=:id AND claim_token=:claim_token RETURNING id
        """),
            {
                "attempts": attempts,
                "error": error[:_LAST_ERROR_MAX_CHARS],
                "state": reason or "pending",
                "terminal": reason is not None,
                "backoff": min(2 ** min(attempts, 12), _BACKOFF_CAP_SECONDS),
                "id": row_id,
                "claim_token": claim_token,
            },
        )
        return parked.scalar_one_or_none() is not None


async def _settle_llm_usage_claim(
    db: Any, *, row_id: Any, claim_token: uuid.UUID, session: AsyncSession | None = None
) -> bool:
    """Delete a reconciled LLM-usage row; ``False`` when another worker took over the claim."""
    async with write_scope(db, session) as write_session:
        deleted = await write_session.execute(
            sa.text("DELETE FROM persistence_outbox WHERE id = :id AND claim_token = :claim_token RETURNING id"),
            {"id": row_id, "claim_token": claim_token},
        )
        return deleted.scalar_one_or_none() is not None


async def _apply_llm_usage_hint(db: Any, hint: Any, *, source: str) -> bool:
    """Run provider reconciliation outside the row-lock transaction, holding no session while it runs."""
    # The lease commits and its session closes before the handler's remote work starts.
    [leased] = [lease async for lease in per_item_transactions(db, (hint,), _lease_llm_usage_hint)]
    if leased is None:
        return False
    handler, payload, row_id, prev_attempts, claim_token = leased

    try:
        post_commit = await _invoke_handler(handler, payload, session=None)
    except Exception as exc:  # noqa: BLE001 - retain unknown payment evidence, never infer no spend.
        attempts = prev_attempts + 1
        exhausted = attempts >= get_outbox_retry_policy(_LLM_USAGE_HANDLER).max_attempts
        reason = "terminal" if isinstance(exc, TerminalOutboxError) else "retry_exhausted" if exhausted else None
        retained = await _park_llm_usage_claim(
            db,
            row_id=row_id,
            claim_token=claim_token,
            attempts=attempts,
            error=redact_text(str(exc)),
            reason=reason,
        )
        if retained:
            if reason is not None:
                safe_increment("outbox.dead_letter", tags=[f"reason:{reason}", "handler:record_llm_usage"])
            logger.warning(
                "Outbox LLM-usage reconciliation retained for retry or operator review",
                event="outbox.llm_usage.handler_failed",
                data={
                    "source": source,
                    "row_id": row_id,
                    "attempts": attempts,
                    "reason": reason,
                    "error_type": type(exc).__name__,
                },
                exc_info=True,
            )
        return False

    owns_claim = await _settle_llm_usage_claim(db, row_id=row_id, claim_token=claim_token)
    if owns_claim:
        _schedule_post_commit(post_commit)
    return owns_claim


def _schedule_post_commit(action: OutboxPostCommit | None) -> None:
    if action is None:
        return
    fire_and_forget(action.callback(), description=action.description)


class _UsageEventAlreadyQueued(Exception):
    """Rolls back the enqueue savepoint when the LLM-usage event already has an outbox row."""


_USAGE_COLUMNS = (
    "usage_event_key, usage_tenant_name, usage_user_id, usage_principal_type, usage_created_at, "
    "usage_total_cost_usd, usage_budget_period_start, usage_budget_subject_key, usage_attribution_subject_key, "
    "usage_budget_operation_id, usage_budget_event_key"
)
_INSERT_LLM_USAGE = sa.text(
    f"INSERT INTO persistence_outbox_llm_usage (outbox_id, {_USAGE_COLUMNS}) "  # noqa: S608  # QRY-5[module-constant]: _USAGE_COLUMNS is a fixed column list
    "VALUES (:outbox_id, :usage_event_key, :usage_tenant_name, :usage_user_id, :usage_principal_type, "
    ":usage_created_at, :usage_total_cost_usd, :usage_budget_period_start, :usage_budget_subject_key, "
    ":usage_attribution_subject_key, :usage_budget_operation_id, :usage_budget_event_key) "
    "ON CONFLICT (usage_tenant_name, usage_event_key) WHERE usage_event_key IS NOT NULL DO NOTHING "
    "RETURNING outbox_id"
)


def _handler_transaction_scope(session: Any) -> Any:
    begin_nested = getattr(session, "begin_nested", None)
    if callable(begin_nested):
        return begin_nested()
    return contextlib.nullcontext()


async def enqueue_outbox(
    handler_name: str,
    payload: JsonObject,
    *,
    apply_inline: bool = True,
    session: AsyncSession | None = None,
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

    A caller-provided ``session`` joins the caller's open transaction: the row commits with the caller, and no
    inline apply is scheduled, because the row is not visible until then. The outbox worker applies it; a caller
    that wants the low-latency path calls ``schedule_outbox_apply`` after its own commit.
    """
    enqueue_started = time.perf_counter()
    db = await get_database()
    async with write_scope(db, session) as write_session:
        outbox_id = await enqueue_outbox_in_session(write_session, handler_name, payload)
    safe_histogram(
        "outbox.enqueue.duration_ms",
        (time.perf_counter() - enqueue_started) * 1000.0,
        tags=[f"handler:{handler_name}"],
    )

    if apply_inline and session is None:
        schedule_outbox_apply(outbox_id, handler_name, payload)

    return outbox_id


async def enqueue_outbox_in_session(session: Any, handler_name: str, payload: JsonObject) -> str:
    """Insert an outbox row using the caller's transaction."""
    if handler_name not in _handlers:
        raise ValueError(f"Unknown outbox handler {handler_name!r}. Registered handlers: {sorted(_handlers)}")

    target = _protected_target(handler_name, payload)
    issuer = await capture_current_writer_in_session(session, target) if target is not None else None

    usage_params: dict[str, Any] = {}
    if handler_name == _LLM_USAGE_HANDLER:
        usage_event = LlmUsageOutboxPayload.decode(payload)
        payload = usage_event.to_payload()
        usage_params = usage_event.indexed_column_projection()
    # Tool results and model text ride in these payloads; jsonb rejects NUL.
    payload, nul_count = replace_nul_characters(payload)
    if nul_count:
        log_nul_characters_replaced(table="persistence_outbox", identity=f"handler={handler_name}", count=nul_count)
    if issuer is not None:
        payload = {"version": 1, "writer": issuer.to_payload(), "intent": payload}
    payload_json = json.dumps(payload)
    insert_outbox = sa.text(
        "INSERT INTO persistence_outbox (handler, payload) VALUES (:handler, CAST(:payload AS jsonb)) RETURNING id"
    )
    if handler_name != _LLM_USAGE_HANDLER:
        row = await session.execute(insert_outbox, {"handler": handler_name, "payload": payload_json})
        inserted_id = str(row.scalar_one())
        if issuer is not None:
            await register_writer_intent_in_session(session, issuer, inserted_id)
        return inserted_id
    try:
        async with _handler_transaction_scope(session):
            row = await session.execute(insert_outbox, {"handler": handler_name, "payload": payload_json})
            outbox_id = row.scalar_one()
            usage_row = await session.execute(_INSERT_LLM_USAGE, {"outbox_id": outbox_id, **usage_params})
            if usage_row.scalar_one_or_none() is None:
                # The usage event is already queued: undo this row with the savepoint and reuse that one.
                raise _UsageEventAlreadyQueued
        return str(outbox_id)
    except _UsageEventAlreadyQueued:
        pass
    existing = await session.execute(
        sa.text(
            "SELECT outbox.id, outbox.payload = CAST(:payload AS jsonb) AS payload_matches "
            "FROM persistence_outbox outbox "
            "JOIN persistence_outbox_llm_usage llm_usage ON llm_usage.outbox_id = outbox.id "
            "WHERE outbox.handler = :handler AND llm_usage.usage_tenant_name = :usage_tenant_name "
            "AND llm_usage.usage_event_key = :usage_event_key "
            "ORDER BY outbox.created_at ASC LIMIT 1"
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


def schedule_outbox_apply(outbox_id: str, handler_name: str, payload: JsonObject) -> asyncio.Task[None]:
    """Apply a committed row; callers may await the task before returning to their consumer."""
    if handler_name not in _handlers:
        raise ValueError(f"Unknown outbox handler {handler_name!r}. Registered handlers: {sorted(_handlers)}")

    # Happy-path optimisation: apply the row immediately. The
    # ``fire_and_forget`` task inherits the current tenant / request
    # context (Python 3.11+ ``asyncio.create_task`` copies
    # contextvars), so the apply runs under the right tenant DB.
    task = fire_and_forget(
        _apply_with_claim(outbox_id, handler_name, payload),
        description=f"outbox.apply_inline[{handler_name}]",
    )
    lease = current_root_turn()
    if lease is not None and _protected_target(handler_name, payload) is not None:
        lease.track_save(task)
    return task


async def enqueue_outbox_and_apply(handler_name: str, payload: JsonObject) -> str:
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


async def _claim_matching_hint(session: Any, hint: Any) -> Any:
    """Claim only the exact durable row whose authority was just validated."""
    result = await session.execute(
        skip_locked_claim(
            "SELECT id, handler, payload, attempts, operator_retried_at FROM persistence_outbox "
            "WHERE id = CAST(:id AS uuid) AND next_retry_at <= NOW() FOR UPDATE SKIP LOCKED",
            by_key=True,
        ),
        {"id": hint["id"]},
    )
    row = result.mappings().first()
    if (
        row is None
        or row["handler"] != hint["handler"]
        or row["attempts"] != hint["attempts"]
        or canonical_json_bytes(row["payload"]) != canonical_json_bytes(hint["payload"])
    ):
        return None
    return row


async def _park_hint(session: Any, hint: Any, error: str, *, terminal: bool = False, exponential: bool = True) -> None:
    # Authority failures deliberately acquire no replacement writer permission.
    # After the handler savepoint rolls back, only this unchanged row is parked.
    row = await _claim_matching_hint(session, hint)
    if row is None:
        return
    if terminal:
        await _park_terminal_and_commit(session, row_id=row["id"], prev_attempts=int(row["attempts"]), error=error)
    else:
        await _park_and_commit(
            session,
            row_id=row["id"],
            prev_attempts=int(row["attempts"]),
            error=error,
            exponential=exponential,
            handler_name=row["handler"],
            operator_retry=row["operator_retried_at"] is not None,
        )


async def _decode_hint(session: Any, hint: Any) -> tuple[OutboxHandler, dict[str, Any], Any, Any] | None:
    """The hint's handler, intent, writer issuer and target; ``None`` once an undecodable row is parked."""
    handler_name = hint["handler"]
    handler = _handlers.get(handler_name)
    if handler is None:
        await _park_hint(session, hint, f"unknown handler {handler_name!r}")
        return None
    try:
        payload = _coerce_payload(hint["payload"])
        intent, issuer, target = _decode_writer_intent(handler_name, payload)
        if issuer is not None and target is None:
            raise TerminalOutboxError("A writer issuer requires its protected target")
    except TerminalOutboxError as exc:
        await _park_hint(session, hint, str(exc), terminal=True)
        return None
    except (TypeError, ValueError) as exc:
        await _park_hint(session, hint, f"payload decode failed: {exc}", exponential=False)
        return None
    return handler, intent, issuer, target


async def _apply_row_hint(session: Any, hint: Any, *, source: str) -> tuple[bool, OutboxPostCommit | None]:
    """Both replay paths use owner/claim → scope → outbox → target lock order.

    Returns ``(applied, post_commit)``; the caller schedules ``post_commit`` once its session is closed.
    """
    decoded = await _decode_hint(session, hint)
    if decoded is None:
        return False, None
    handler, intent, issuer, target = decoded
    handler_name = hint["handler"]

    try:
        async with _handler_transaction_scope(session):
            guard = (
                guard_saved_writer_in_session(session, issuer, target, outbox_id=str(hint["id"]))
                if issuer is not None and target is not None  # an issuer without a target was parked above
                else contextlib.nullcontext()
            )
            async with guard:
                row = await _claim_matching_hint(session, hint)
                if row is None:
                    return False, None
                if issuer is not None and not _handler_accepts_session(handler):
                    raise TerminalOutboxError("Protected outbox handlers require the guarded persistence session")
                post_commit = await _invoke_handler(handler, intent, session=session)
                await session.execute(sa.text("DELETE FROM persistence_outbox WHERE id = :id"), {"id": row["id"]})
                if issuer is not None:
                    await release_writer_intent_in_session(session, issuer, str(row["id"]))
    except (TerminalOutboxError, RootTurnAuthorityLost) as exc:
        await _park_hint(session, hint, str(exc), terminal=True)
        logger.error(
            "Outbox intent reached a terminal failure; row parked for operator action",
            event=f"outbox.{'inline_apply' if source == 'inline' else source}.terminal_failure",
            data={"handler_name": handler_name, "row_id": str(hint["id"]), "error_type": type(exc).__name__},
        )
    except Exception as exc:  # noqa: BLE001 — durable row remains available for retry
        await _park_hint(session, hint, str(exc))
        logger.warning(
            "Outbox handler failed; row retained for retry",
            event=f"outbox.{'inline_apply' if source == 'inline' else source}.handler_failed",
            data={"handler_name": handler_name, "row_id": str(hint["id"]), "error_type": type(exc).__name__},
            exc_info=True,
        )
    else:
        try:
            await session.commit()
        except Exception as exc:  # noqa: BLE001 — commit acknowledgement may be indeterminate
            logger.warning(
                "Outbox handler succeeded but commit acknowledgement failed; worker will retry",
                event=f"outbox.{'inline_apply' if source == 'inline' else source}.release_failed",
                data={"handler_name": handler_name, "row_id": str(hint["id"]), "error_type": type(exc).__name__},
                exc_info=True,
            )
            await session.rollback()
            return False, None
        return True, post_commit
    return False, None


_DISCOVER_BY_ID = sa.text("SELECT id, handler, payload, attempts FROM persistence_outbox WHERE id = CAST(:id AS uuid)")


async def _discover_and_apply_in_session(
    session: AsyncSession, query: sa.TextClause, params: dict[str, Any], *, source: str
) -> tuple[Any, bool, OutboxPostCommit | None]:
    """Read one row hint and apply it in ``session``, returning ``(hint, applied, post_commit)``.

    LLM-usage rows are only discovered here: their reconciliation runs in ``_finish_discovered`` once this session
    is closed, so it never nests.
    """
    hint = (await session.execute(query, params)).mappings().first()
    if hint is None or hint["handler"] == _LLM_USAGE_HANDLER:
        return hint, False, None
    applied, post_commit = await _apply_row_hint(session, hint, source=source)
    return hint, applied, post_commit


async def _finish_discovered(
    db: Any, hint: Any, applied: bool, post_commit: OutboxPostCommit | None, *, source: str
) -> bool:
    """Work that must hold no discovery session: LLM-usage reconciliation, then post-commit scheduling."""
    if hint["handler"] == _LLM_USAGE_HANDLER:
        return await _apply_llm_usage_hint(db, hint, source=source)
    # Post-commit work runs as its own task; scheduling it after the session closes keeps that task lease-free.
    _schedule_post_commit(post_commit)
    return applied


async def _apply_outbox_id(outbox_id: str, session: AsyncSession) -> tuple[Any, bool, OutboxPostCommit | None]:
    """Discover one row by id and apply it in ``session``, which this row's apply owns and commits."""
    return await _discover_and_apply_in_session(session, _DISCOVER_BY_ID, {"id": outbox_id}, source="inline")


async def _apply_with_claim(outbox_id: str, handler_name: str, _payload: dict[str, Any]) -> None:
    """Scheduling arguments identify work, never its authority or durable contents."""
    try:
        db = await get_database()
        async for hint, applied, post_commit in per_item_transactions(db, (outbox_id,), _apply_outbox_id):
            if hint is not None:
                await _finish_discovered(db, hint, applied, post_commit, source="inline")
    except Exception as exc:  # noqa: BLE001 — discovery failure cannot discard the durable row
        logger.warning(
            "Outbox inline discovery failed; worker will retry",
            event="outbox.inline_apply.discovery_failed",
            data={"handler_name": handler_name, "row_id": outbox_id, "error_type": type(exc).__name__},
            exc_info=True,
        )


class OutboxQueue(Enum):
    """Worker-owned queues; financial workers cannot execute arbitrary handlers."""

    ALL = "all"
    FINANCIAL_PROJECTIONS = "financial_projections"
    GENERAL = "general"


_FINANCIAL_PROJECTION_HANDLERS = (
    "('record_llm_usage', 'record_llm_request_snapshot', 'release_llm_budget_reservations')"
)
_OUTBOX_QUEUE_PREDICATES = {
    OutboxQueue.ALL: "",
    OutboxQueue.FINANCIAL_PROJECTIONS: f" AND handler IN {_FINANCIAL_PROJECTION_HANDLERS}",
    OutboxQueue.GENERAL: f" AND handler NOT IN {_FINANCIAL_PROJECTION_HANDLERS}",
}


async def drain_outbox(limit: int = 50, *, queue: OutboxQueue = OutboxQueue.ALL) -> int:
    """Apply at most limit discovered rows, retaining each row's commit/parking boundary."""
    if not isinstance(queue, OutboxQueue):
        raise ValueError("Outbox queue must be an OutboxQueue")
    predicate = _OUTBOX_QUEUE_PREDICATES[queue]
    db = await get_database()
    processed = 0
    discovered_ids: list[str] = []

    async def apply_next(_tick: int, session: AsyncSession) -> tuple[Any, bool, OutboxPostCommit | None]:
        """Discover and apply the next due row in its own session; the hint is ``None`` when no row is due."""
        return await _discover_and_apply_in_session(
            session,
            sa.text(
                "SELECT id, handler, payload, attempts FROM persistence_outbox "  # noqa: S608  # QRY-5[literal-fragment]: predicate from the closed _OUTBOX_QUEUE_PREDICATES map
                f"WHERE next_retry_at <= NOW(){predicate} AND id != ALL(CAST(:discovered_ids AS uuid[])) "
                "ORDER BY next_retry_at ASC LIMIT 1"
            ),
            {"discovered_ids": discovered_ids},
            source="worker",
        )

    async for hint, applied, post_commit in per_item_transactions(db, range(limit), apply_next):
        if hint is None:
            break
        # A concurrently claimed row must not monopolize this bounded tick.
        discovered_ids.append(str(hint["id"]))
        if await _finish_discovered(db, hint, applied, post_commit, source="worker"):
            processed += 1
    return processed


class OutboxQueueDepth(TypedDict):
    pending: int
    oldest_pending_at: datetime | None
    terminal: int
    dispatched_provider_attempts: int


async def get_outbox_queue_depth(*, session: AsyncSession | None = None) -> OutboxQueueDepth:
    """Return claimable and terminal persistence-outbox depth."""
    db = await get_database()
    async with session_scope(db, session) as read_session:
        result = await read_session.execute(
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
    """Accept the two actual JSONB driver representations, requiring an object."""
    value = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(value, dict):
        raise ValueError(f"Unexpected outbox payload type: {type(value).__name__}")
    return value


async def _park_and_commit(
    session: Any,
    *,
    row_id: Any,
    prev_attempts: int,
    error: str,
    exponential: bool = True,
    handler_name: str = "",
    operator_retry: bool = False,
) -> int:
    """Commit one failed attempt, parking permanently when its budget ends.

    Ordinary failures back off exponentially to one hour; malformed payloads
    wait one hour between attempts. An operator grant permits one attempt.
    """
    attempts = prev_attempts + 1
    if operator_retry or attempts >= get_outbox_retry_policy(handler_name).max_attempts:
        return await _park_terminal_and_commit(
            session,
            row_id=row_id,
            prev_attempts=prev_attempts,
            error=error,
            reason="retry_exhausted",
        )
    backoff = min(2 ** min(attempts, 12), _BACKOFF_CAP_SECONDS) if exponential else _BACKOFF_CAP_SECONDS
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
    reason: Literal["terminal", "retry_exhausted"] = "terminal",
) -> int:
    attempts = prev_attempts + 1
    await session.execute(
        sa.text(
            """
            UPDATE persistence_outbox
            SET attempts = :attempts,
                last_error = :error,
                state = :state,
                claim_token = NULL,
                claimed_at = NULL,
                next_retry_at = 'infinity'::timestamptz
            WHERE id = :id
            """
        ),
        {
            "attempts": attempts,
            "error": redact_text(error)[:_LAST_ERROR_MAX_CHARS],
            "state": reason,
            "id": row_id,
        },
    )
    await session.commit()
    safe_increment("outbox.dead_letter", tags=[f"reason:{reason}"])
    logger.error(
        "Outbox entry parked for operator review",
        event="outbox.dead_letter",
        data={"row_id": str(row_id), "attempts": attempts, "reason": reason},
    )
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
                state = 'pending',
                claim_token = NULL,
                claimed_at = NULL,
                next_retry_at = NOW() + make_interval(secs => :backoff)
            WHERE id = :id
            """
        ),
        {
            "attempts": attempts,
            "error": redact_text(error)[:_LAST_ERROR_MAX_CHARS],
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
