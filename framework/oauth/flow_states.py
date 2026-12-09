"""The one store for in-flight OAuth authorization flows (``oauth_flow_states``, CQ-094).

Slack installs, Slack user links, MCP server grants and provider connections all run the same shape of flow: a
single-use ``state`` handed to the provider, a subject it is bound to, a short expiry and a consumption. Each used to
keep its own table and its own expiry sweep; they now share one table that only this module reads or writes (rule
DATA-7/oauth-flow-state-store). Rows are keyed by the SHA-256 of the state, never the state itself.

Integrations validate their own bindings on the row this module returns; expiry is enforced here on load and
consume, and expired rows are deleted by the ``oauth_flow_state_reaper`` scheduled job (:data:`DELETE_EXPIRED_BATCH`).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
import hashlib
from typing import Any, Literal, TypeVar
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.migration_models import OAuthFlowState
from framework.database.queue_claim import skip_locked_claim

FlowKind = Literal["slack_install", "slack_user_link", "mcp_server", "connection"]
FlowStatus = Literal["pending", "completed", "failed"]

REAPER_JOB_TYPE = "oauth_flow_state_reaper"

_T = TypeVar("_T")


def required(value: _T | None, column: str) -> _T:
    """A kind-specific column that ``ck_oauth_flow_states_subject`` guarantees for the loaded row's kind."""
    if value is None:
        raise RuntimeError(f"oauth_flow_states row is missing {column} required by its flow kind")
    return value


def state_hash(state: str) -> str:
    """The row key for ``state``: lowercase hex SHA-256 of its UTF-8 bytes."""
    return hashlib.sha256(state.encode("utf-8")).hexdigest()


def new_flow_state(
    *,
    kind: FlowKind,
    state: str,
    expires_at: datetime,
    created_at: datetime,
    tenant_id: str | None = None,
    user_id: str | None = None,
    bot_id: UUID | None = None,
    server_id: str | UUID | None = None,
    provider_id: str | None = None,
    redirect_uri: str | None = None,
    payload: Mapping[str, Any] | None = None,
) -> OAuthFlowState:
    """A new pending flow row; the caller adds it to its session and commits."""
    return OAuthFlowState(
        state_hash=state_hash(state),
        flow_kind=kind,
        user_id=user_id,
        bot_id=bot_id,
        server_id=server_id,
        provider_id=provider_id,
        redirect_uri=redirect_uri,
        # A tenant database is the tenant (DATA-4); the Slack kinds keep the tenant they were started for as
        # provenance in the payload and bind to it on consume.
        payload={**(payload or {}), **({"tenant_id": tenant_id} if tenant_id is not None else {})},
        expires_at=expires_at,
        created_at=created_at,
    )


def _bound(column: str, value: object) -> sa.ColumnElement[bool]:
    if column == "tenant_id":
        return OAuthFlowState.payload["tenant_id"].astext == value
    return getattr(OAuthFlowState, column) == value


def _key(kind: FlowKind, state: str) -> tuple[sa.ColumnElement[bool], sa.ColumnElement[bool]]:
    return OAuthFlowState.state_hash == state_hash(state), OAuthFlowState.flow_kind == kind


async def load_flow_state(
    session: AsyncSession, *, kind: FlowKind, state: str, for_update: bool = False
) -> OAuthFlowState | None:
    """The ``kind`` flow ``state`` names, whatever its expiry or consumption; ``for_update`` locks it."""
    statement = sa.select(OAuthFlowState).where(*_key(kind, state))
    if for_update:
        statement = statement.with_for_update()
    return (await session.execute(statement)).scalar_one_or_none()


async def consume_flow_state(
    session: AsyncSession,
    *,
    kind: FlowKind,
    state: str,
    now: datetime,
    bound_to: Mapping[str, object] | None = None,
) -> OAuthFlowState | None:
    """Atomically consume an unexpired, unconsumed flow whose columns equal ``bound_to``; ``None`` if none does."""
    conditions = [
        *_key(kind, state),
        OAuthFlowState.consumed_at.is_(None),
        OAuthFlowState.expires_at > now,
        *(_bound(column, value) for column, value in (bound_to or {}).items()),
    ]
    result = await session.execute(
        sa.update(OAuthFlowState)
        .where(*conditions)
        .values(consumed_at=now)
        .returning(OAuthFlowState)
        .execution_options(synchronize_session=False)
    )
    return result.scalar_one_or_none()


async def discard_flow_state(session: AsyncSession, *, kind: FlowKind, state: str, now: datetime) -> None:
    """Consume a pending flow without using it (the provider denied, or the callback carried no code)."""
    await session.execute(
        sa.update(OAuthFlowState)
        .where(*_key(kind, state), OAuthFlowState.consumed_at.is_(None))
        .values(consumed_at=now)
    )


async def fail_pending_flow(
    session: AsyncSession,
    *,
    kind: FlowKind,
    state: str,
    reason: str,
    now: datetime,
    keep_for: timedelta,
    only_unconsumed: bool,
) -> None:
    """Record a pending flow as failed (and consumed), kept ``keep_for`` so its owner can read the outcome."""
    conditions = [*_key(kind, state), OAuthFlowState.flow_status == "pending"]
    if only_unconsumed:
        conditions.append(OAuthFlowState.consumed_at.is_(None))
    await session.execute(
        sa.update(OAuthFlowState)
        .where(*conditions)
        .values(flow_status="failed", failure_reason=reason, consumed_at=now, expires_at=now + keep_for)
    )


async def complete_consumed_flow(
    session: AsyncSession, *, kind: FlowKind, state: str, now: datetime, keep_for: timedelta
) -> int:
    """Record a consumed, pending flow as completed; returns how many rows changed (0 or 1)."""
    result = await session.execute(
        sa.update(OAuthFlowState)
        .where(*_key(kind, state), OAuthFlowState.flow_status == "pending", OAuthFlowState.consumed_at.is_not(None))
        .values(flow_status="completed", failure_reason=None, expires_at=now + keep_for)
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def fail_pending_server_flows(session: AsyncSession, *, server_id: str, reason: str, now: datetime) -> None:
    """Fail every unconsumed MCP flow for ``server_id`` (its client setup changed under them)."""
    await session.execute(
        sa.update(OAuthFlowState)
        .where(
            OAuthFlowState.flow_kind == "mcp_server",
            OAuthFlowState.server_id == server_id,
            OAuthFlowState.flow_status == "pending",
            OAuthFlowState.consumed_at.is_(None),
        )
        .values(flow_status="failed", failure_reason=reason, consumed_at=now)
    )


async def complete_grant_flows(
    session: AsyncSession, *, server_id: str, user_id: str, grant_id: str, keep_for: timedelta
) -> frozenset[str]:
    """Complete the consumed MCP flows that produced ``grant_id``; returns their state hashes."""
    result = await session.execute(
        sa.update(OAuthFlowState)
        .where(
            OAuthFlowState.flow_kind == "mcp_server",
            OAuthFlowState.server_id == server_id,
            OAuthFlowState.user_id == user_id,
            OAuthFlowState.credential_grant_id == grant_id,
            OAuthFlowState.consumed_at.is_not(None),
            OAuthFlowState.flow_status == "pending",
        )
        .values(flow_status="completed", failure_reason=None, expires_at=sa.func.clock_timestamp() + keep_for)
        .returning(OAuthFlowState.state_hash)
    )
    return frozenset(result.scalars())


# An expired MCP flow whose code was already exchanged stays while its grant still waits for projection: the
# projection step completes that flow and the card that started it, and the owner polls its outcome.
# A ``LIMIT :limit ... SKIP LOCKED`` delete for the scheduled reaper, which runs it in bounded batches (DATA-7).
DELETE_EXPIRED_BATCH = skip_locked_claim("""
    WITH expired AS (
        SELECT flow.state_hash FROM oauth_flow_states flow
        WHERE flow.expires_at < statement_timestamp()
          AND NOT (
              flow.flow_kind = 'mcp_server' AND flow.consumed_at IS NOT NULL AND flow.flow_status = 'pending'
              AND EXISTS (
                  SELECT 1 FROM mcp_credentials credential
                  WHERE credential.server_id = flow.server_id AND credential.user_id = flow.user_id
                    AND credential.credential_scope = 'user' AND credential.auth_type = 'oauth'
                    AND credential.oauth_grant_id = flow.credential_grant_id
                    AND credential.status = 'pending_projection'
              )
          )
        ORDER BY flow.expires_at LIMIT :limit FOR UPDATE SKIP LOCKED
    )
    DELETE FROM oauth_flow_states flow USING expired WHERE flow.state_hash = expired.state_hash
""")


__all__ = [
    "DELETE_EXPIRED_BATCH",
    "REAPER_JOB_TYPE",
    "FlowKind",
    "FlowStatus",
    "complete_consumed_flow",
    "complete_grant_flows",
    "consume_flow_state",
    "discard_flow_state",
    "fail_pending_flow",
    "fail_pending_server_flows",
    "load_flow_state",
    "new_flow_state",
    "state_hash",
]
