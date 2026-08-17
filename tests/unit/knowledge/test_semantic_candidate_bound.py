"""Semantic candidate amplification is bounded at the DB layer.

For the retrieval tool's default ``limit=5`` the stacked multipliers used to
be: per-KB top_k 10 (x2) -> expanded_top_k 20 (x2) -> mixin threshold
candidate factor 80 (x4) -> per-probe SQL LIMIT 640 (x8 DB over-fetch), with
``ef_search`` forced up to 640 — per query variant, per probe, per KB. The
mixin factor is gone and the DB layer owns the ONE candidate factor:
per-probe LIMIT = max(top_k * 4, 64) = 80 for the same request, ef_search
stays at its configured 200.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from framework.knowledge.base import Document
from framework.knowledge.vectordb.pgvector_db import PGVectorDB

pytestmark = [pytest.mark.unit]


class _FakeTransaction:
    async def __aenter__(self) -> _FakeTransaction:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None


class _FakeConn:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.executed_sql: list[str] = []
        self.fetch_calls: list[tuple[str, tuple[Any, ...]]] = []

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction()

    async def execute(self, sql: str, *params: Any) -> None:
        self.executed_sql.append(sql)

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        self.fetch_calls.append((sql, params))
        return self.rows


class _FakeAcquire:
    def __init__(self, conn: _FakeConn) -> None:
        self.conn = conn

    async def __aenter__(self) -> _FakeConn:
        return self.conn

    async def __aexit__(self, *args: Any) -> None:
        return None


class _FakePool:
    def __init__(self, conn: _FakeConn) -> None:
        self.conn = conn

    def acquire(self) -> _FakeAcquire:
        return _FakeAcquire(self.conn)


def _make_db(rows: list[dict[str, Any]]) -> tuple[PGVectorDB, _FakeConn]:
    db = PGVectorDB(dsn="postgresql://unit-test", kb_id="kb-1")
    conn = _FakeConn(rows)
    db._pool = _FakePool(conn)  # type: ignore[assignment]

    async def _noop_ensure_pool() -> None:
        return None

    db._ensure_pool = _noop_ensure_pool  # type: ignore[method-assign]
    return db, conn


def _row(index: int, similarity: float) -> dict[str, Any]:
    return {
        "id": f"chunk-{index:03d}",
        "content": f"content {index}",
        "chunk_metadata": {},
        "document_id": f"doc-{index:03d}",
        "chunk_index": index,
        "source_file": "f.txt",
        "s3_key": None,
        "similarity": similarity,
    }


@pytest.mark.asyncio
async def test_per_probe_limit_and_ef_search_for_tool_limit_5() -> None:
    """The tool's limit=5 chain (expanded per-KB top_k=20) lands at LIMIT 80 / ef_search 200.

    Fail-on-baseline: the mixin's x4 threshold factor and the DB's x8
    over-fetch stacked to a per-probe LIMIT of 640 with ef_search forced to
    640.
    """
    db, conn = _make_db(rows=[])

    await db.hybrid_search(
        query_embedding=[1.0, 0.0],
        query="q",
        top_k=20,
        threshold=0.45,
        search_type="semantic",
    )

    ef_statements = [sql for sql in conn.executed_sql if "hnsw.ef_search" in sql]
    assert len(ef_statements) == 1
    ef_value = int(re.search(r"ef_search = (\d+)", ef_statements[0]).group(1))
    assert ef_value == 200, f"ef_search should stay at the configured 200, got {ef_value} (baseline: 640)"

    assert len(conn.fetch_calls) == 1
    sql, params = conn.fetch_calls[0]
    # Bind order: kb_id, body vector literal, body weight, candidate LIMIT.
    # The one ``cand`` bind serves both the per-probe LIMIT and the outer
    # LIMIT, so the whole candidate pool is returned for threshold gating.
    cand_limit = params[-1]
    assert cand_limit == 80, f"per-probe LIMIT must be max(20*4, 64)=80, got {cand_limit} (baseline: 640)"
    cand_ph = f"${len(params)}"
    assert sql.rstrip().endswith(f"LIMIT {cand_ph}"), "outer LIMIT must return the whole candidate pool"


@pytest.mark.asyncio
async def test_threshold_heavy_search_still_fills_top_k() -> None:
    """Equivalence guard: with most candidates under the threshold, the
    over-fetched pool still fills top_k with qualifying results."""
    top_k = 20
    qualifying = [_row(i, similarity=0.9 - i * 0.001) for i in range(25)]
    below_threshold = [_row(100 + i, similarity=0.1) for i in range(55)]
    db, _conn = _make_db(rows=qualifying + below_threshold)

    results = await db.hybrid_search(
        query_embedding=[1.0, 0.0],
        query="q",
        top_k=top_k,
        threshold=0.45,
        search_type="semantic",
    )

    assert len(results) == top_k
    assert all(isinstance(doc, Document) and score >= 0.45 for doc, score in results)
