"""QRY-3/hnsw-without-timeout: functions that tune `hnsw.*` with no statement bound."""

from __future__ import annotations

from rules import _qry
from rules.engine.api import PRODUCTION, Rule, Visitor

RULE = Rule(
    id="QRY-3/hnsw-without-timeout",
    title="hnsw search without a statement bound",
    mode="block",
    detector=Visitor(_qry.hnsw_without_timeout),
    scope=PRODUCTION,
    fix=(
        "Call `apply_profile(session, TimeoutProfile.X)` in the search's transaction or set statement_timeout next to "
        "the hnsw setting."
    ),
    example="agentflow_core/knowledge/vectordb/pgvector_db.py search_chunks: TimeoutProfile.VECTOR_SEARCH",
    rationale=(
        "Raising ef_search makes one vector query arbitrarily slow; without a bound it holds a connection indefinitely."
    ),
)
