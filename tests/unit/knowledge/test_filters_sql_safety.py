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


def test_empty_filters_sql_normalizes_to_none() -> None:
    request = KBSearchRequest(query="support", filters_sql="  ")
    params = SearchParams(filters_sql="  ")

    assert request.filters_sql is None
    assert params.filters_sql is None
    assert PGVectorDB._sanitize_filters_sql("  ") is None
