from __future__ import annotations

from pydantic import ValidationError
import pytest

from app.endpoints.knowledge_bases.models import KBSearchRequest
from app.endpoints.knowledge_bases_catalog import KBSearchRequest as AgentKBSearchRequest
from framework.knowledge.search_models import SearchParams
from framework.knowledge.vectordb.pgvector_db import PGVectorDB

pytestmark = pytest.mark.unit


def test_kb_search_request_rejects_filters_sql() -> None:
    with pytest.raises(ValidationError, match="metadata_filters"):
        KBSearchRequest(query="support", filters_sql="chunk_metadata->>'region' = 'EU'")


def test_agent_kb_search_request_rejects_filters_sql() -> None:
    with pytest.raises(ValidationError, match="metadata_filters"):
        AgentKBSearchRequest(query="support", filters_sql="chunk_metadata->>'region' = 'EU'")


def test_search_params_rejects_filters_sql() -> None:
    with pytest.raises(ValueError, match="metadata_filters"):
        SearchParams(filters_sql="chunk_metadata->>'region' = 'EU'")


def test_pgvector_rejects_filters_sql_for_direct_calls() -> None:
    with pytest.raises(ValueError, match="metadata_filters"):
        PGVectorDB._sanitize_filters_sql("chunk_metadata->>'region' = 'EU'")


def test_pgvector_rejects_unknown_metadata_operator_for_direct_calls() -> None:
    pgvector = PGVectorDB(dsn="postgresql://test", kb_id="kb_1")

    # `$foo` is not a real op; this guards the future-proofing contract that
    # genuinely-unknown ops still raise (range + membership ops are accepted).
    with pytest.raises(ValueError, match="Unsupported metadata filter operators"):
        pgvector._compile_filters({"region": {"$foo": "EU"}})


def test_empty_filters_sql_normalizes_to_none() -> None:
    request = KBSearchRequest(query="support", filters_sql="  ")
    params = SearchParams(filters_sql="  ")

    assert request.filters_sql is None
    assert params.filters_sql is None
    assert PGVectorDB._sanitize_filters_sql("  ") is None


def _compile(filters: dict) -> tuple[str, list]:
    """Compile filters via a fresh PGVectorDB instance — no DB connection needed."""
    return PGVectorDB(dsn="postgresql://test", kb_id="kb_1")._compile_filters(filters)


def test_pgvector_compiles_eq_membership_op_in_dict_form() -> None:
    """``{"field": {"$eq": "value"}}`` compiles to ``field = $1`` — matching
    the in-memory backend's expressiveness so the validator's accept-set
    actually translates to working SQL.
    """
    sql, params = _compile({"region": {"$eq": "EU"}})
    assert "= $1::text" in sql
    assert params == ["EU"]


def test_pgvector_compiles_ne_with_null_safety() -> None:
    """``$ne`` must reject missing-field rows (``IS NOT NULL`` guard) so
    the SQL backend matches the in-memory ``_match_membership`` semantics."""
    sql, params = _compile({"region": {"$ne": "EU"}})
    assert "IS NOT NULL" in sql
    assert "!= $1::text" in sql
    assert params == ["EU"]


def test_pgvector_compiles_in_and_nin_membership_ops() -> None:
    in_sql, in_params = _compile({"region": {"$in": ["EU", "US"]}})
    assert "IN ($1::text, $2::text)" in in_sql
    assert in_params == ["EU", "US"]

    nin_sql, nin_params = _compile({"region": {"$nin": ["EU", "US"]}})
    # $nin must also exclude NULLs to match in-memory semantics.
    assert "IS NOT NULL" in nin_sql
    assert "NOT IN ($1::text, $2::text)" in nin_sql
    assert nin_params == ["EU", "US"]


def test_pgvector_empty_in_and_nin_short_circuit() -> None:
    """``$in: []`` matches nothing (``FALSE``); ``$nin: []`` matches
    everything (``TRUE``). Postgres rejects empty ``IN ()`` syntactically,
    so the compiler must emit a constant rather than an empty list.
    """
    in_sql, _ = _compile({"region": {"$in": []}})
    assert "FALSE" in in_sql

    nin_sql, _ = _compile({"region": {"$nin": []}})
    assert "TRUE" in nin_sql


def test_pgvector_compiles_exists_via_jsonb_has_key() -> None:
    """``$exists`` operates on the JSON key, not the cast value — so the
    compiler emits ``chunk_metadata ? 'field'`` rather than the column
    expression. Truthy presence + falsey absence both round-trip.
    """
    present_sql, present_params = _compile({"region": {"$exists": True}})
    assert "chunk_metadata ? 'region'" in present_sql
    assert present_params == []

    absent_sql, absent_params = _compile({"region": {"$exists": False}})
    assert "NOT (chunk_metadata ? 'region')" in absent_sql
    assert absent_params == []


def test_pgvector_compiles_mixed_range_and_membership_ops() -> None:
    """``{"$gte": 5, "$ne": 3}`` is a real compiler use case — both ops
    must compose into one ``AND``-joined clause."""
    sql, params = _compile({"score": {"$gte": 5, "$ne": 3}})
    assert ">= $1::text" in sql
    assert "IS NOT NULL" in sql
    assert "!= $2::text" in sql
    assert params == [5, 3]


def test_pgvector_in_op_rejects_non_list() -> None:
    with pytest.raises(ValueError, match=r"\$in expects a list"):
        _compile({"region": {"$in": "EU"}})


def test_pgvector_exists_rejects_non_bool() -> None:
    with pytest.raises(ValueError, match=r"\$exists expects a bool"):
        _compile({"region": {"$exists": "yes"}})
