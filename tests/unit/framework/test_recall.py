"""Sanity tests for the archival recall SQL constants."""

from typing import Any

import pytest

from framework.memory.recall import ARCHIVAL_RECALL_SQL
from tests.utils.postgresql_helpers import make_postgresql_db


def test_archival_recall_sql_uses_or_semantics():
    assert "replace(plainto_tsquery('english', :query)::text, '&', '|')" in ARCHIVAL_RECALL_SQL


def test_archival_recall_sql_guards_empty_tsquery_with_nullif():
    assert "NULLIF(replace(plainto_tsquery('english', :query)::text, '&', '|'), '')::tsquery" in ARCHIVAL_RECALL_SQL
    assert "replace(plainto_tsquery('english', :query)::text, '&', '|')::tsquery" not in ARCHIVAL_RECALL_SQL


def test_archival_recall_sql_threads_all_bind_params():
    for param in (":user_id", ":agent_id", ":query", ":min_score", ":limit"):
        assert param in ARCHIVAL_RECALL_SQL


def test_archival_recall_sql_targets_memory_rows():
    assert "FROM memories" in ARCHIVAL_RECALL_SQL
    assert "kind = 'archival'" in ARCHIVAL_RECALL_SQL
    assert "deleted_at IS NULL" in ARCHIVAL_RECALL_SQL


def test_archival_recall_sql_handles_empty_query_branch():
    assert "WHEN :query = '' THEN 1.0" in ARCHIVAL_RECALL_SQL
    assert ":query = ''\n      OR" in ARCHIVAL_RECALL_SQL


def test_archival_recall_sql_casts_min_score_for_asyncpg():
    assert "CAST(:min_score AS double precision)" in ARCHIVAL_RECALL_SQL


def test_archival_recall_sql_orders_user_scope_above_agent_scope():
    assert "CASE WHEN scope = 'user' THEN 0 ELSE 1 END" in ARCHIVAL_RECALL_SQL


def test_archival_recall_sql_guards_agent_branch_against_null_agent_id():
    assert "CAST(:agent_id AS TEXT) IS NOT NULL" in ARCHIVAL_RECALL_SQL


class _RecordingSession:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, dict[str, Any]]] = []

    async def execute(self, statement, params: Any | None = None):
        self.calls.append((statement, params or {}))

        class _Result:
            def scalar_one(self_inner) -> int:  # noqa: N805
                return 1

            def mappings(self_inner):  # noqa: N805
                class _Empty:
                    def all(self_inner2) -> list[Any]:  # noqa: N805
                        return []

                return _Empty()

        return _Result()


class _SessionCtx:
    def __init__(self, session: _RecordingSession) -> None:
        self._session = session

    async def __aenter__(self) -> _RecordingSession:
        return self._session

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


@pytest.mark.asyncio
async def test_recall_archival_memories_binds_none_for_agent_id_when_no_agent():
    db = make_postgresql_db()
    session = _RecordingSession()
    db._async_session_factory = lambda: _SessionCtx(session)  # type: ignore[assignment]

    await db.recall_archival_memories("u1", "renewal", agent_id=None, limit=10)

    _, fts_params = session.calls[-1]
    assert fts_params["agent_id"] is None


@pytest.mark.asyncio
async def test_recall_archival_memories_binds_agent_id_when_agent_present():
    db = make_postgresql_db()
    session = _RecordingSession()
    db._async_session_factory = lambda: _SessionCtx(session)  # type: ignore[assignment]

    await db.recall_archival_memories("u1", "renewal", agent_id="agent-x", limit=10)

    _, fts_params = session.calls[-1]
    assert fts_params["agent_id"] == "agent-x"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_limit", [0, -1, -100])
async def test_recall_archival_memories_rejects_non_positive_limit(bad_limit: int):
    db = make_postgresql_db()
    with pytest.raises(ValueError, match="limit must be a positive integer"):
        await db.recall_archival_memories(
            "u1",
            "query",
            agent_id=None,
            limit=bad_limit,
            min_score=0.0,
        )
