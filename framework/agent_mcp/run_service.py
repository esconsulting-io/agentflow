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
from typing import Any, Final, Literal
import uuid

from sqlalchemy import text as sa_text

from framework.database.connection import get_async_session

RunStatus = Literal["running", "completed", "failed"]

# A finished run answers identical calls for this long; after that the same message starts a new turn.
REUSE_WINDOW_SECONDS: Final = 15 * 60
# An older unfinished run reports uncertain completion. Age alone never authorizes replaying its side effects.
STALE_RUN_SECONDS: Final = 30 * 60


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
    "(status = 'running' AND updated_at < now() - make_interval(secs => :stale_seconds)) AS stale "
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
    *, grant_id: str, request_key: str, conversation_id: str | None
) -> tuple[AgentMcpRun, bool]:
    """Return ``(run, created)``. Reuse unfinished and recently completed runs; failures are retried.

    A stale timestamp cannot prove a running turn stopped before making side effects. Keep its request identity;
    a caller must deliberately supply a new request_id to start another turn instead of automatically replaying it.

    A transaction-scoped advisory lock on ``(grant, key)`` makes two concurrent identical calls agree on one run.
    """
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa_text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": f"agent_mcp_run:{grant_id}:{request_key}"},
        )
        existing = await session.execute(
            sa_text(
                _RUN_SELECT + "WHERE grant_id = :grant_id AND request_key = :request_key "
                "AND (status = 'running' "
                "OR (status = 'completed' AND updated_at > now() - make_interval(secs => :reuse_seconds))) "
                "ORDER BY created_at DESC LIMIT 1"
            ),
            {
                "grant_id": grant_id,
                "request_key": request_key,
                "reuse_seconds": REUSE_WINDOW_SECONDS,
                "stale_seconds": STALE_RUN_SECONDS,
            },
        )
        row = existing.first()
        if row is not None:
            return _row_to_run(row), False
        run_id = str(uuid.uuid4())
        await session.execute(
            sa_text(
                "INSERT INTO agent_mcp_runs (id, grant_id, request_key, conversation_id, status) "
                "VALUES (:id, :grant_id, :request_key, :conversation_id, 'running')"
            ),
            {"id": run_id, "grant_id": grant_id, "request_key": request_key, "conversation_id": conversation_id},
        )
    return (
        AgentMcpRun(
            id=run_id, grant_id=grant_id, conversation_id=conversation_id, status="running", result=None, stale=False
        ),
        True,
    )


async def finish_run(
    *, run_id: str, status: Literal["completed", "failed"], conversation_id: str | None, result: dict[str, Any]
) -> None:
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa_text(
                "UPDATE agent_mcp_runs SET status = :status, result = CAST(:result AS jsonb), "
                "conversation_id = COALESCE(:conversation_id, conversation_id), updated_at = now() "
                "WHERE id = :run_id AND status = 'running'"
            ),
            {"run_id": run_id, "status": status, "result": json.dumps(result), "conversation_id": conversation_id},
        )


async def get_run(*, run_id: str, grant_id: str) -> AgentMcpRun | None:
    """A run, only if it belongs to ``grant_id`` (a client can never read another grant's runs)."""
    async with get_async_session() as session:
        result = await session.execute(
            sa_text(_RUN_SELECT + "WHERE id = :run_id AND grant_id = :grant_id"),
            {"run_id": run_id, "grant_id": grant_id, "stale_seconds": STALE_RUN_SECONDS},
        )
        row = result.first()
    return _row_to_run(row) if row is not None else None
