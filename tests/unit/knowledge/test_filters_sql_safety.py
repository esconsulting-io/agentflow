from __future__ import annotations

from pydantic import ValidationError
import pytest

from app.endpoints.knowledge_bases_catalog import KBSearchRequest as AgentKBSearchRequest
from app.schemas.knowledge_bases import KBSearchRequest
from framework.knowledge.vectordb.pgvector_db import PGVectorDB

pytestmark = pytest.mark.unit


def test_kb_search_request_rejects_filters_sql() -> None:
    with pytest.raises(ValidationError, match="metadata_filters"):
        KBSearchRequest(query="support", filters_sql="chunk_metadata->>'region' = 'EU'")


def test_agent_kb_search_request_rejects_filters_sql() -> None:
    with pytest.raises(ValidationError, match="metadata_filters"):
        AgentKBSearchRequest(query="support", filters_sql="chunk_metadata->>'region' = 'EU'")


def test_pgvector_rejects_unknown_metadata_operator_for_direct_calls() -> None:
    pgvector = PGVectorDB(dsn="postgresql://test", kb_id="kb_1")

    # `$foo` is not a real op; this guards the future-proofing contract that
    # genuinely-unknown ops still raise (range + membership ops are accepted).
    with pytest.raises(ValueError, match="Unsupported metadata filter operator"):
        pgvector._compile_filters({"region": {"$foo": "EU"}})


def test_empty_filters_sql_normalizes_to_none() -> None:
    request = KBSearchRequest(query="support", filters_sql="  ")

    assert request.filters_sql is None
