from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.exceptions import ToolError
from tools.internal import retrieval as retrieval_module

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def _collect(generator):
    return [item async for item in generator]


async def test_retrieval_validates_limit(monkeypatch):
    captured: dict[str, object] = {}

    monkeypatch.setattr(
        retrieval_module,
        "_get_available_kbs",
        AsyncMock(return_value=[SimpleNamespace(id="kb-1", name="Docs")]),
    )

    async def _fake_search_multiple_kbs(*, params, limit, **_kwargs):
        captured["params"] = params
        captured["limit"] = limit
        return {"results": [], "total_results": 0, "search_metadata": {"limit": limit}}

    monkeypatch.setattr(retrieval_module, "search_multiple_kbs", _fake_search_multiple_kbs)

    await _collect(retrieval_module.retrieval(query=" docs ", limit=12))

    assert captured["limit"] == 12
    assert captured["params"].top_k == 12

    with pytest.raises(ToolError, match="limit must be between"):
        await _collect(retrieval_module.retrieval(query="docs", limit=10000))


async def test_retrieval_rejects_blank_query():
    with pytest.raises(ToolError, match="query is required"):
        await _collect(retrieval_module.retrieval(query="   "))


async def test_retrieval_rejects_non_exact_search_type():
    with pytest.raises(ToolError, match="search_type must be"):
        await _collect(retrieval_module.retrieval(query="docs", search_type=" HYBRID "))


async def test_retrieval_rejects_hidden_advanced_options():
    with pytest.raises(TypeError, match="unexpected keyword argument"):
        await _collect(retrieval_module.retrieval(query="docs", top_k=12))


async def test_retrieval_schema_bounds_limit():
    schema = retrieval_module.retrieval.get().input_schema_openai
    limit_schema = schema["properties"]["limit"]

    assert limit_schema["minimum"] == retrieval_module._MIN_RETRIEVAL_LIMIT
    assert limit_schema["maximum"] == retrieval_module._MAX_RETRIEVAL_LIMIT


async def test_list_knowledge_bases_omits_plumbing_fields(monkeypatch):
    updated_at = datetime(2026, 7, 5, 12, 30, tzinfo=UTC)
    kb = SimpleNamespace(
        id="kb-1",
        name="Product Docs",
        description="Canonical product documentation",
        updated_at=updated_at,
        vector_db_type="pgvector",
        reranker_model="reranker",
        contextual_model="contextual",
        group="Product",
        tags=["docs"],
    )
    monkeypatch.setattr(retrieval_module, "_get_available_kbs", AsyncMock(return_value=[kb]))
    monkeypatch.setattr(
        retrieval_module,
        "_get_kb_counts_from_database",
        AsyncMock(return_value={"kb-1": {"file_count": 2, "chunk_count": 12}}),
    )

    result = (await _collect(retrieval_module.list_knowledge_bases()))[0]

    assert "timestamp" not in result
    assert result["total_count"] == 1
    assert result["knowledge_bases"] == [
        {
            "id": "kb-1",
            "name": "Product Docs",
            "description": "Canonical product documentation",
            "file_count": 2,
            "chunk_count": 12,
            "updated_at": updated_at.isoformat(),
            "group": "Product",
            "tags": ["docs"],
        }
    ]
    assert "vector_db_type" not in result["knowledge_bases"][0]
    assert "enable_reranking" not in result["knowledge_bases"][0]
    assert "enable_contextual_retrieval" not in result["knowledge_bases"][0]


async def test_list_knowledge_bases_raises_tool_error_on_db_failure(monkeypatch):
    monkeypatch.setattr(
        retrieval_module,
        "_get_available_kbs",
        AsyncMock(side_effect=RuntimeError("database unavailable")),
    )

    with pytest.raises(ToolError, match="Failed to list knowledge bases"):
        await _collect(retrieval_module.list_knowledge_bases())
