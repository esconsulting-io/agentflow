"""Pending approvals are filtered, counted and paged in SQL, so a page never reads the tenant's approval history."""

from datetime import datetime, timedelta, timezone
import os
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agentflow_core.artifacts import artifact_service
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.database.base import PendingApprovalPosition
from agentflow_core.database.migration_models import ArtifactInstance
from agentflow_core.database.postgresql import PostgreSQLSessionPool

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _row(
    approval_id: str,
    *,
    user: str = "alice",
    tool: str = "Delete_File",
    status: str = "pending",
    requested: datetime,
    expires: datetime | None = None,
    escalated: bool = False,
    draft: str | None = None,
) -> dict:
    timeout = 60 if expires is not None or escalated else None
    content_expires = requested + timedelta(seconds=60) if timeout else None
    return {
        "id": approval_id,
        "conversation_id": "conversation",
        "artifact_type": "approval_request",
        "draft_owner_call_id": draft,
        "content": {
            "tool_id": "tool",
            "tool_name": tool,
            "user_id": user,
            "description": None,
            "agent_name": "MainAgent",
            "call_id": None,
            "timeout_seconds": timeout,
            "timestamp": requested.isoformat(),
            "expires_at": (expires if not escalated else content_expires).isoformat() if timeout else None,
            "arguments": {"payload": "x" * 1000},
        },
        "state": {
            "status": status,
            "escalated": escalated,
            **({"expires_at": expires.isoformat()} if escalated and expires is not None else {}),
        },
    }


@pytest.mark.parametrize("history", [1, 40])
async def test_pending_approvals_page_in_sql_with_exact_order_filters_and_totals(monkeypatch, history):
    schema = "pending_approvals_" + uuid.uuid4().hex
    engine = create_async_engine(os.environ["DATABASE_URL"], connect_args={"server_settings": {"search_path": schema}})
    now = datetime.now(timezone.utc)
    rows = [
        # Escalated sorts first even though it is the oldest; its state.expires_at (future) governs expiry.
        _row("p-escalated", requested=now - timedelta(hours=2), expires=now + timedelta(minutes=5), escalated=True),
        _row("p-new", requested=now - timedelta(minutes=1)),
        _row("p-tie-b", requested=now - timedelta(minutes=2)),
        _row("p-tie-a", requested=now - timedelta(minutes=2)),
        _row("p-expired", requested=now - timedelta(minutes=30), expires=now - timedelta(minutes=29)),
        _row("other-user", user="bob", requested=now),
        _row("other-tool", tool="read_file", requested=now),
        _row("hidden-draft", requested=now, draft="unpublished-call"),
        # Decided history: what the old Python path loaded on every request.
        *(_row(f"decided-{i}", status="approved", requested=now - timedelta(days=1)) for i in range(history)),
    ]
    try:
        async with engine.begin() as conn:
            await conn.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
            await conn.execute(sa.text("CREATE TABLE conversations(id varchar(255) PRIMARY KEY)"))
            await conn.run_sync(ArtifactInstance.__table__.create)
            await conn.execute(sa.text("INSERT INTO conversations(id) VALUES ('conversation')"))
            await conn.execute(sa.insert(ArtifactInstance), rows)

        database = object.__new__(PostgreSQLSessionPool)
        database.async_session_factory = async_sessionmaker(engine)

        async def get_database():
            return database

        monkeypatch.setattr(artifact_service, "get_database", get_database)
        transferred: list[int] = []
        sa.event.listen(
            engine.sync_engine, "after_cursor_execute", lambda _c, cursor, *_: transferred.append(cursor.rowcount)
        )

        first = await ArtifactService.list_pending_approval_requests(
            approver_id="alice", tool_name="delete_file", include_expired=False, limit=3, include_counts=True
        )
        assert [request.id for request in first.approvals] == ["p-escalated", "p-new", "p-tie-b"]
        assert (first.total, first.expired) == (4, 0)
        # One count row and one page of `limit` rows, however long the decided history is.
        assert transferred == [1, 3]

        last = first.approvals[-1]
        rest = await ArtifactService.list_pending_approval_requests(
            approver_id="alice",
            tool_name="delete_file",
            include_expired=False,
            limit=3,
            after=PendingApprovalPosition(escalated=last.escalated, timestamp=last.timestamp, id=last.id),
        )
        assert [request.id for request in rest.approvals] == ["p-tie-a"]

        with_expired = await ArtifactService.list_pending_approval_requests(
            approver_id="alice", tool_name=None, include_expired=True, limit=None, include_counts=True
        )
        # No tool filter: alice's read_file request is listed too.
        assert [request.id for request in with_expired.approvals] == [
            "p-escalated",
            "other-tool",
            "p-new",
            "p-tie-b",
            "p-tie-a",
            "p-expired",
        ]
        assert (with_expired.total, with_expired.expired) == (6, 1)
    finally:
        async with engine.begin() as conn:
            await conn.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
