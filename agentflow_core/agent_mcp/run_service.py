"""``ask_agent`` runs (tenant ``agent_mcp_runs`` table): one row per agent turn started over MCP.

MCP clients retry a tool call that timed out, and a model may re-issue the same call. Each run is keyed by
``(grant, request_key)`` where the key hashes the conversation, the message and an optional client ``request_id``. A
call that matches a running or recently finished run returns that run instead of starting another agent turn. The
run id is also the chat ``message_id``, so core's own per-message dedupe sees a retry as the same turn as well.

Rows hold the final answer, so ``get_agent_run`` works from any API instance, not only the one that ran the turn.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import TYPE_CHECKING, Any, Final, Literal
import uuid

from sqlalchemy import text as sa_text

from agentflow_core.database.connection import tenant_session_scope, tenant_write_scope
from agentflow_core.database.queue_claim import skip_locked_claim

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

RunStatus = Literal["running", "completed", "failed"]

# A finished run answers identical calls for this long; after that the same message starts a new turn.
REUSE_WINDOW_SECONDS: Final = 15 * 60
RUN_LEASE_SECONDS: Final = 90
RUN_HEARTBEAT_SECONDS: Final = 15
RUN_RETENTION_DAYS: Final = 30
MAINTENANCE_BATCH_SIZE: Final = 500
_PROCESS_OWNER_ID = str(uuid.uuid4())
UNCERTAIN_RUN_ERROR: Final = (
    "Completion of this run cannot be confirmed. Check the conversation before deliberately "
    "sending the message again with a new request_id."
)


@dataclass(frozen=True, slots=True)
class AgentMcpRun:
    id: str
    grant_id: str
    conversation_id: str | None
    status: RunStatus
    result: dict[str, Any] | None
    stale: bool


def run_request_key(*, conversation_id: str | None, message: str, request_id: str | None) -> str:
    material = json.dumps([conversation_id, message, request_id], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(material.encode()).hexdigest()


_RUN_SELECT = (
    "SELECT id, grant_id, conversation_id, status, result, "
    "(status = 'running' AND lease_expires_at <= now()) AS stale "
    "FROM agent_mcp_runs "
)


def _row_to_run(row: Any) -> AgentMcpRun:
    mapping = row._mapping
    result = mapping["result"]
    return AgentMcpRun(
        id=mapping["id"],
        grant_id=mapping["grant_id"],
        conversation_id=mapping["conversation_id"],
        status=mapping["status"],
        result=result if isinstance(result, dict) else None,
        stale=bool(mapping["stale"]),
    )


async def start_or_reuse_run(
    *,
    grant_id: str,
    request_key: str,
    conversation_id: str | None,
    owner_id: str = _PROCESS_OWNER_ID,
    session: AsyncSession | None = None,
) -> tuple[AgentMcpRun, bool]:
    """Return ``(run, created)``. Reuse unfinished and recently completed runs; failures are retried.

    A stale timestamp cannot prove a running turn stopped before making side effects. Keep its request identity;
    a caller must deliberately supply a new request_id to start another turn instead of automatically replaying it.

    A transaction-scoped advisory lock on ``(grant, key)`` makes two concurrent identical calls agree on one run.
    """
    async with tenant_write_scope(session) as scoped:
        await scoped.execute(
            sa_text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": f"agent_mcp_run:{grant_id}:{request_key}"},
        )
        existing = await scoped.execute(
            sa_text(
                _RUN_SELECT + "WHERE grant_id = :grant_id AND request_key = :request_key "
                "AND (status = 'running' OR (status = 'failed' AND result->>'completion_uncertain' = 'true') "
                "OR (status = 'completed' AND updated_at > now() - make_interval(secs => :reuse_seconds))) "
                "ORDER BY created_at DESC LIMIT 1"
            ),
            {
                "grant_id": grant_id,
                "request_key": request_key,
                "reuse_seconds": REUSE_WINDOW_SECONDS,
            },
        )
        row = existing.first()
        if row is not None:
            return _row_to_run(row), False
        run_id = str(uuid.uuid4())
        await scoped.execute(
            sa_text(
                "INSERT INTO agent_mcp_runs (id, grant_id, request_key, conversation_id, status, "
                "lease_owner_id, lease_expires_at) "
                "VALUES (:id, :grant_id, :request_key, :conversation_id, 'running', CAST(:owner AS uuid), "
                "clock_timestamp() + make_interval(secs => :lease_seconds))"
            ),
            {
                "id": run_id,
                "grant_id": grant_id,
                "request_key": request_key,
                "conversation_id": conversation_id,
                "owner": owner_id,
                "lease_seconds": RUN_LEASE_SECONDS,
            },
        )
    return (
        AgentMcpRun(
            id=run_id, grant_id=grant_id, conversation_id=conversation_id, status="running", result=None, stale=False
        ),
        True,
    )


async def finish_run(
    *,
    run_id: str,
    status: Literal["completed", "failed"],
    conversation_id: str | None,
    result: dict[str, Any],
    owner_id: str = _PROCESS_OWNER_ID,
    session: AsyncSession | None = None,
) -> bool:
    async with tenant_write_scope(session) as scoped:
        # Lock first: UPDATE predicates can be evaluated before a tuple-lock wait.
        locked = await scoped.execute(sa_text("SELECT id FROM agent_mcp_runs WHERE id=:id FOR UPDATE"), {"id": run_id})
        if locked.scalar_one_or_none() is None:
            return False
        updated = await scoped.execute(
            sa_text(
                "UPDATE agent_mcp_runs SET status = :status, result = CAST(:result AS jsonb), "
                "conversation_id = COALESCE(:conversation_id, conversation_id), updated_at = now() "
                "WHERE id = :run_id AND status = 'running' AND lease_owner_id = CAST(:owner AS uuid) "
                "AND lease_expires_at > clock_timestamp() RETURNING id"
            ),
            {
                "run_id": run_id,
                "status": status,
                "result": json.dumps(result),
                "conversation_id": conversation_id,
                "owner": owner_id,
            },
        )

        return updated.scalar_one_or_none() is not None


async def get_run(*, run_id: str, grant_id: str, session: AsyncSession | None = None) -> AgentMcpRun | None:
    """A run, only if it belongs to ``grant_id`` (a client can never read another grant's runs)."""
    async with tenant_session_scope(session) as scoped:
        result = await scoped.execute(
            sa_text(_RUN_SELECT + "WHERE id = :run_id AND grant_id = :grant_id"),
            {"run_id": run_id, "grant_id": grant_id},
        )
        row = result.first()
    return _row_to_run(row) if row is not None else None


async def renew_run_lease(
    *, run_id: str, owner_id: str = _PROCESS_OWNER_ID, session: AsyncSession | None = None
) -> bool:
    """Renew only this process's live lease; an expired owner cannot reclaim a run."""
    async with tenant_write_scope(session) as scoped:
        # Lock first: UPDATE predicates can be evaluated before a tuple-lock wait.
        locked = await scoped.execute(sa_text("SELECT id FROM agent_mcp_runs WHERE id=:id FOR UPDATE"), {"id": run_id})
        if locked.scalar_one_or_none() is None:
            return False
        renewed = await scoped.execute(
            sa_text(
                "UPDATE agent_mcp_runs SET lease_expires_at=clock_timestamp()+make_interval(secs=>:lease_seconds), "
                "updated_at=now() "
                "WHERE id=:id AND status='running' AND lease_owner_id=CAST(:owner AS uuid) "
                "AND lease_expires_at>clock_timestamp() RETURNING id"
            ),
            {"id": run_id, "owner": owner_id, "lease_seconds": RUN_LEASE_SECONDS},
        )
        return renewed.scalar_one_or_none() is not None


async def maintain_runs(*, limit: int = MAINTENANCE_BATCH_SIZE, session: AsyncSession | None = None) -> tuple[int, int]:
    """Fence expired owners and prune ordinary results in bounded, replica-safe batches.

    Uncertain failures retain a compact dedupe marker until their grant is revoked. Removing that identity would
    silently authorize an identical retry to repeat side effects whose completion is unknown.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5000:
        raise ValueError("limit must be an integer between 1 and 5000")
    async with tenant_write_scope(session) as scoped:
        expired = await scoped.execute(
            skip_locked_claim("""
            WITH expired AS (
                SELECT id FROM agent_mcp_runs WHERE status='running' AND lease_expires_at<=now()
                ORDER BY lease_expires_at,id FOR UPDATE SKIP LOCKED LIMIT :limit
            )
            UPDATE agent_mcp_runs run SET status='failed', updated_at=now(),
                result=jsonb_build_object('conversation_id',run.conversation_id,'error',CAST(:error AS text),
                                          'completion_uncertain',true)
            FROM expired WHERE run.id=expired.id RETURNING run.id
        """),
            {"limit": limit, "error": UNCERTAIN_RUN_ERROR},
        )
        expired_count = len(expired.all())
        deleted = await scoped.execute(
            skip_locked_claim("""
            WITH retained AS (
                SELECT run.id FROM agent_mcp_runs run JOIN agent_mcp_grants grant_row ON grant_row.id=run.grant_id
                WHERE run.status<>'running' AND run.updated_at<now()-make_interval(days=>:days)
                  AND (run.result->>'completion_uncertain' IS DISTINCT FROM 'true' OR grant_row.revoked_at IS NOT NULL)
                ORDER BY run.updated_at,run.id FOR UPDATE OF run SKIP LOCKED LIMIT :limit
            )
            DELETE FROM agent_mcp_runs run USING retained WHERE run.id=retained.id RETURNING run.id
        """),
            {"limit": limit, "days": RUN_RETENTION_DAYS},
        )
        return expired_count, len(deleted.all())
