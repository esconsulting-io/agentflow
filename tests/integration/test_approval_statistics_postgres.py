"""Admin metrics count durable requests and return bounded aggregates, never request payloads."""

from datetime import datetime, timedelta, timezone
import os
from types import SimpleNamespace
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agentflow_core.approvals import approval_statistics
from agentflow_core.approvals.approval_statistics import ApprovalStatisticsUnavailable, load_approval_statistics
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.database.base import ArtifactData
from agentflow_core.database.migration_models import ArtifactInstance

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("copies", [1, 25])
async def test_approval_metrics_are_durable_calendar_correct_and_one_query(monkeypatch, copies):
    schema = "approval_stats_" + uuid.uuid4().hex
    engine = create_async_engine(os.environ["DATABASE_URL"], connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine)
    now = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
    fixtures = [
        ("a", "approved", now - timedelta(days=1), None, 100, "alice"),
        ("a", "approved", now - timedelta(hours=1), None, 4, "alice"),
        ("a", "pending", now - timedelta(minutes=3), now + timedelta(minutes=1), None, "alice"),
        ("a", "denied", now - timedelta(minutes=40), None, 2, "alice"),
        (
            "a",
            "timeout",
            now - timedelta(minutes=30),
            now - timedelta(minutes=30) + timedelta(seconds=90),
            3600,
            "alice",
        ),
        ("a", "orphaned", now - timedelta(minutes=20), None, 1200, "alice"),
        (
            "a",
            "cancelled",
            now - timedelta(minutes=10),
            now - timedelta(minutes=10) + timedelta(seconds=30),
            40,
            "alice",
        ),
        ("a", "pending", now - timedelta(minutes=1), now + timedelta(minutes=1), None, "bob"),
        ("b", "pending", now - timedelta(minutes=5), None, None, "alice"),
        ("b", "pending", now - timedelta(minutes=10), now - timedelta(minutes=9), None, "alice"),
        ("b", "approved", now + timedelta(days=1), None, 2, "alice"),
        ("b", "approved", now - timedelta(minutes=6), None, 0, "alice"),
    ]
    try:
        async with engine.begin() as conn:
            await conn.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
            await conn.execute(sa.text("CREATE TABLE conversations(id varchar(255) PRIMARY KEY)"))
            await conn.run_sync(ArtifactInstance.__table__.create)
            await conn.execute(sa.text("INSERT INTO conversations(id) VALUES ('conversation')"))
            rows = []
            for copy in range(copies):
                for index, (tool, status, requested, expires, duration, user) in enumerate(fixtures):
                    rows.append(
                        {
                            "id": f"approval-{copy}-{index}",
                            "conversation_id": "conversation",
                            "artifact_type": "approval_request",
                            "draft_owner_call_id": None,
                            "content": {
                                "tool_id": tool,
                                "tool_name": "Old name" if index == 0 else "Renamed tool",
                                "user_id": user,
                                "description": None,
                                "agent_name": "MainAgent",
                                "call_id": None,
                                "timeout_seconds": int((expires - requested).total_seconds()) if expires else None,
                                "timestamp": requested.isoformat(),
                                "expires_at": expires.isoformat() if expires else None,
                                "arguments": {"unneeded_payload": "x" * 1000},
                            },
                            "state": {
                                "status": status,
                                "escalated": False,
                                "responded_at": (requested + timedelta(seconds=duration)).isoformat()
                                if duration is not None
                                else None,
                                "response_time_seconds": 99999,
                            },
                        }
                    )
            # Validate fixture payloads through the normal durable reader before testing their SQL projection.
            for row in rows:
                ArtifactService.approval_request_from_artifact(
                    ArtifactData(
                        id=row["id"],
                        conversation_id=row["conversation_id"],
                        artifact_type=row["artifact_type"],
                        content=row["content"],
                        state=row["state"],
                    )
                )
            rows.extend(
                [
                    {**rows[0], "id": "hidden-draft", "draft_owner_call_id": "unpublished-call"},
                    {**rows[0], "id": "other-artifact", "artifact_type": "question_request"},
                ]
            )
            await conn.execute(sa.insert(ArtifactInstance), rows)

        async def database():
            return SimpleNamespace(async_session_factory=sessions)

        monkeypatch.setattr(approval_statistics, "get_database", database)
        queries = []
        sa.event.listen(
            engine.sync_engine, "before_cursor_execute", lambda _conn, _cursor, sql, *_: queries.append(sql)
        )
        transferred_rows = []
        sa.event.listen(
            engine.sync_engine,
            "after_cursor_execute",
            lambda _conn, cursor, *_: transferred_rows.append(cursor.rowcount),
        )
        result = await load_approval_statistics(approver_id="alice", now=now)
        assert len(queries) == 1
        assert transferred_rows == [3]
        assert set(result.tools) == {"a", "b"}
        assert result.tools["a"].model_dump() == {
            "tool_id": "a",
            "tool_name": "Renamed tool",
            "total_requests": 8 * copies,
            "approved_count": 2 * copies,
            "denied_count": copies,
            "timeout_count": copies,
            "cancelled_count": copies,
            "orphaned_count": copies,
            "success_rate": 0.25,
            "avg_response_time": pytest.approx(226 / 5),
            "first_request": now - timedelta(days=1),
            "last_request": now - timedelta(minutes=1),
        }
        assert result.tools["b"].avg_response_time == 1.0
        assert result.dashboard.total_pending == 2 * copies
        assert result.dashboard.expiring_soon == copies
        assert result.dashboard.total_today == 10 * copies
        assert result.dashboard.approval_rate == pytest.approx(1 / 3)
        assert result.dashboard.avg_response_time == pytest.approx(228 / 7)
        queries.clear()
        transferred_rows.clear()
        scoped = await load_approval_statistics(tool_id="a", now=now)
        assert len(queries) == 1
        assert set(scoped.tools) == {"a"}
        assert scoped.tools["a"] == result.tools["a"]
        assert transferred_rows == [2]
        queries.clear()
        transferred_rows.clear()
        dashboard = await load_approval_statistics(approver_id="alice", now=now, include_tools=False)
        assert len(queries) == 1
        assert transferred_rows == [1]
        assert dashboard.tools == {}
        assert dashboard.dashboard == result.dashboard
        if copies == 1:
            async with engine.begin() as conn:
                await conn.execute(
                    sa.text('UPDATE artifact_instances SET state = state || \'{"status":"unknown"}\'::jsonb')
                )
            with pytest.raises(ApprovalStatisticsUnavailable, match="temporarily unavailable"):
                await load_approval_statistics(now=now)
            async with engine.begin() as conn:
                await conn.execute(sa.text("DELETE FROM artifact_instances"))
            empty = await load_approval_statistics(now=now)
            assert empty.tools == {}
            assert empty.dashboard.total_today == 0
            assert empty.dashboard.total_pending == 0
            assert empty.dashboard.approval_rate == 0.0
            assert empty.dashboard.avg_response_time == 0.0
    finally:
        async with engine.begin() as conn:
            await conn.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
