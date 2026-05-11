"""Sanity tests for the archival recall SQL constants.

The full FTS query runs against a real Postgres database; behavioural tests
live in ``tests/integration``. Here we only assert the SQL surface — bind
parameters and FTS shape — to catch accidental edits to the constant.
"""

from typing import Any

import pytest

from framework.memory.recall import ARCHIVAL_RECALL_SQL
from tests.utils.postgresql_helpers import make_postgresql_db


def test_archival_recall_sql_uses_or_semantics():
    """Mirror the KB pgvector path: rewrite plainto_tsquery with `|` so a
    multi-word query matches blocks that contain ANY of the tokens, not all
    of them. AND-semantics would be too restrictive for short archival
    blocks against multi-word queries."""
    assert "replace(plainto_tsquery('english', :query)::text, '&', '|')" in ARCHIVAL_RECALL_SQL


def test_archival_recall_sql_guards_empty_tsquery_with_nullif():
    """``plainto_tsquery`` returns the empty tsquery for stopword-only inputs
    like ``"what is the"``. Casting that to ``tsquery`` raises a syntax
    error; ``NULLIF(..., '')`` converts the empty text to NULL so the cast
    yields NULL, ``tsvector @@ NULL`` is NULL, and the WHERE clause cleanly
    excludes the row."""
    assert "NULLIF(replace(plainto_tsquery('english', :query)::text, '&', '|'), '')::tsquery" in ARCHIVAL_RECALL_SQL
    # The raw form (no NULLIF) must not appear anywhere — every cast must be
    # guarded.
    assert "replace(plainto_tsquery('english', :query)::text, '&', '|')::tsquery" not in ARCHIVAL_RECALL_SQL


def test_archival_recall_sql_threads_all_bind_params():
    """Every required parameter must appear so the caller can't silently
    omit one and have the query do the wrong thing."""
    for param in (":user_id", ":block_type", ":agent_subject_id", ":query", ":min_score", ":limit"):
        assert param in ARCHIVAL_RECALL_SQL


def test_archival_recall_sql_handles_empty_query_branch():
    """Empty query must short-circuit to view-all (score=1.0) without
    invoking ts_rank or min_score filtering."""
    assert "WHEN :query = '' THEN 1.0" in ARCHIVAL_RECALL_SQL
    assert ":query = ''\n      OR" in ARCHIVAL_RECALL_SQL


def test_archival_recall_sql_casts_min_score_for_asyncpg():
    """asyncpg can't infer the type of a NULL bind parameter, so the SQL
    must cast ``:min_score`` to double precision explicitly. Otherwise
    ``min_score=None`` raises an AmbiguousParameterError at query time."""
    assert "CAST(:min_score AS double precision)" in ARCHIVAL_RECALL_SQL


def test_archival_recall_sql_orders_user_scope_above_agent_scope():
    """User-scope ranks above agent-scope on score ties (matches the
    BM25-lite priority that lived in `recall_archival_entries`)."""
    assert "CASE WHEN subject_type = 'user' THEN 0 ELSE 1 END" in ARCHIVAL_RECALL_SQL


def test_archival_recall_sql_guards_agent_branch_against_null_subject_id():
    """When the caller has no agent, ``:agent_subject_id`` is bound as NULL
    and the agent-scope OR-branch must short-circuit — otherwise a stray
    block with ``subject_id = ''`` (or any other agent row) could leak into
    a user-only recall."""
    assert "CAST(:agent_subject_id AS TEXT) IS NOT NULL" in ARCHIVAL_RECALL_SQL


# ---------------------------------------------------------------------------
# DB-layer call-site bindings: ``recall_archival_blocks`` must pass ``None``
# (not ``""``) as ``:agent_subject_id`` when the caller has no agent, so the
# guarded SQL branch above can short-circuit. These tests capture the bind
# params from a synthetic AsyncSession.
# ---------------------------------------------------------------------------


class _RecordingSession:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, dict[str, Any]]] = []

    async def execute(self, statement, params: Any | None = None):
        self.calls.append((statement, params or {}))

        class _Result:
            def scalar_one(self_inner) -> int:  # noqa: N805
                # Presence check uses ``scalar_one()`` — return a positive
                # count so the early-None branch doesn't fire.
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
async def test_recall_archival_blocks_binds_none_for_agent_subject_id_when_no_agent():
    """Regression: passing ``agent_id=None`` previously bound ``""`` as
    ``:agent_subject_id``, which could have matched agent-scope rows with
    ``subject_id = ''``. After the fix the bind must be ``None`` so the
    NULL-cast guard short-circuits the agent OR-branch in SQL."""
    db = make_postgresql_db()
    session = _RecordingSession()
    db._async_session_factory = lambda: _SessionCtx(session)  # type: ignore[assignment]

    await db.recall_archival_blocks("u1", "renewal", agent_id=None, limit=10)

    # Last execute is the FTS query (presence check runs first).
    _, fts_params = session.calls[-1]
    assert fts_params["agent_subject_id"] is None


@pytest.mark.asyncio
async def test_recall_archival_blocks_binds_subject_id_when_agent_present():
    db = make_postgresql_db()
    session = _RecordingSession()
    db._async_session_factory = lambda: _SessionCtx(session)  # type: ignore[assignment]

    await db.recall_archival_blocks("u1", "renewal", agent_id="agent-x", limit=10)

    _, fts_params = session.calls[-1]
    assert fts_params["agent_subject_id"] == "u1:agent-x"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_limit", [0, -1, -100])
async def test_recall_archival_blocks_rejects_non_positive_limit(bad_limit: int):
    """``limit`` is required and must be positive — silent coercion of None/0
    to a hidden default (50) hides caller bugs, so the function refuses
    invalid limits up front."""
    db = make_postgresql_db()
    with pytest.raises(ValueError, match="limit must be a positive integer"):
        await db.recall_archival_blocks(
            "u1",
            "query",
            agent_id=None,
            block_type="archival",
            limit=bad_limit,
            min_score=None,
        )
