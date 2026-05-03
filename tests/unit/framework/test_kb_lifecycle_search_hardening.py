import asyncio
from unittest.mock import AsyncMock

import pytest

from framework.knowledge.base import Document
from framework.knowledge.exceptions import SearchError
from framework.knowledge.kb_persistence import build_kb_cache_fingerprint
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.multi_kb_search import search_multiple_kbs
from framework.knowledge.search_models import ProcessedQuery, SearchParams, SearchResponse, SearchResult
from framework.knowledge.search_orchestrator import ResultProcessor


class FakeVectorDB:
    def __init__(self, documents: list[dict] | None = None):
        self.documents = documents or []
        self.deleted: list[str] = []

    async def list_documents(self):
        return list(self.documents)

    async def delete_document_chunks(self, document_id: str) -> int:
        self.deleted.append(document_id)
        self.documents = [doc for doc in self.documents if doc.get("document_id") != document_id]
        return 1

    async def document_count(self) -> int:
        return len(self.documents)


def _kb_with_fake_vector(documents: list[dict] | None = None) -> KnowledgeBase:
    kb = KnowledgeBase(name="kb", description="test", source_paths=[], tenant="tenant-a")
    kb._vector_db = FakeVectorDB(documents)
    kb._db_backed = True
    kb.save_to_database = AsyncMock(return_value=kb.id)  # type: ignore[method-assign]
    return kb


@pytest.mark.asyncio
async def test_add_content_remembers_successful_s3_source_path(monkeypatch):
    kb = _kb_with_fake_vector()
    kb._initialized = True
    monkeypatch.setattr(
        kb,
        "process_file_incrementally",
        AsyncMock(return_value={"status": "added", "document_id": "uploaded"}),
    )

    result = await kb.add_content(s3_key="knowledge_bases/kb/uploaded.pdf")

    assert result["status"] == "added"
    assert kb.source_paths == ["knowledge_bases/kb/uploaded.pdf"]
    kb.save_to_database.assert_awaited()


@pytest.mark.asyncio
async def test_kb_search_applies_top_level_timeout(monkeypatch):
    kb = KnowledgeBase(name="kb", description="test", source_paths=[], tenant="tenant-a")

    async def slow_search(*_args, **_kwargs):
        await asyncio.sleep(0.05)

    monkeypatch.setattr("framework.knowledge.search_config.get_performance_constant", lambda *_args: 0.001)
    monkeypatch.setattr("framework.knowledge.search_orchestrator.SearchOrchestrator.search", slow_search)

    with pytest.raises(SearchError, match="timed out"):
        await kb.search("slow", params=SearchParams())


@pytest.mark.asyncio
async def test_multi_kb_timeout_includes_initialization(monkeypatch):
    class SlowInitKB:
        id = "kb-id"
        name = "slow-kb"
        _initialized = False

        async def initialize(self):
            await asyncio.sleep(0.05)

        async def search(self, **_kwargs):
            return [Document(id="doc", content="content", metadata={"score": 1.0})]

    monkeypatch.setattr("framework.knowledge.multi_kb_search._get_kb_search_timeout", lambda: 0.001)

    result = await search_multiple_kbs(knowledge_bases=[SlowInitKB()], params=SearchParams(query="q"), limit=1)

    assert result["total_results"] == 0
    assert result["search_metadata"]["errors"][0]["error"] == "timeout"


@pytest.mark.asyncio
async def test_rerank_false_overrides_configured_reranker():
    kb = KnowledgeBase(name="kb", description="test", source_paths=[], reranker_model="reranker", tenant="tenant-a")
    fake_reranker = AsyncMock()
    fake_reranker.rerank = AsyncMock(return_value=[])
    kb._reranker = fake_reranker

    processor = ResultProcessor(kb)
    search_result = SearchResult(
        document=Document(id="doc", content="content", metadata={"source": "semantic"}),
        score=0.9,
        source_query="q",
        source_type="semantic",
    )

    docs = await processor.process_results([search_result], SearchParams(rerank=False), processed_query=AsyncMock())

    assert len(docs) == 1
    fake_reranker.rerank.assert_not_awaited()


@pytest.mark.asyncio
async def test_keyword_search_with_default_mmr_does_not_embed_for_mmr(monkeypatch):
    kb = KnowledgeBase(name="kb", description="test", source_paths=[], tenant="tenant-a")
    kb._embedder = AsyncMock()
    kb._embedder.embed_query = AsyncMock(side_effect=AssertionError("keyword search should not embed for MMR"))

    async def _keyword_response(_self, params):
        return SearchResponse(
            results=[Document(id="doc", content="content", metadata={"score": 1.0})],
            total_found=1,
            search_time_ms=1.0,
            query_processing=ProcessedQuery(original_query=params.query, processed_query=params.query),
            query_embedding=None,
        )

    monkeypatch.setattr("framework.knowledge.search_orchestrator.SearchOrchestrator.search", _keyword_response)

    results = await kb._search_impl("pricing", params=SearchParams(search_type="keyword", enable_mmr=True))

    assert [doc.id for doc in results] == ["doc"]
    kb._embedder.embed_query.assert_not_awaited()


def test_kb_reranker_uses_configured_model(monkeypatch):
    captured: dict[str, object] = {}

    class _FakeReranker:
        def __init__(self, *, model: str, top_n: int | None = None) -> None:
            captured["model"] = model
            captured["top_n"] = top_n

    monkeypatch.setattr("framework.knowledge.rerankers.litellm_reranker.LiteLLMReranker", _FakeReranker)

    kb = KnowledgeBase(
        name="kb",
        description="test",
        source_paths=[],
        reranker_model="cohere/custom-rerank",
        reranker_top_n=4,
        tenant="tenant-a",
    )

    assert kb.reranker is not None
    assert captured == {"model": "cohere/custom-rerank", "top_n": 4}


def test_kb_cache_fingerprint_changes_when_kb_metadata_changes():
    base_kb = KnowledgeBase(
        name="kb",
        description="test",
        source_paths=["s3://bucket/doc.pdf"],
        tenant="tenant-a",
        kb_metadata={"audience": "sales"},
    )
    updated_kb = KnowledgeBase(
        name="kb",
        description="test",
        source_paths=["s3://bucket/doc.pdf"],
        tenant="tenant-a",
        kb_metadata={"audience": "support"},
    )

    assert build_kb_cache_fingerprint(base_kb) != build_kb_cache_fingerprint(updated_kb)


def test_metadata_filters_reject_unknown_operator():
    with pytest.raises(ValueError, match="Unsupported metadata filter operator"):
        SearchParams(metadata_filters={"category": {"$regex": "finance"}})


def test_metadata_filters_bound_list_length():
    with pytest.raises(ValueError, match="lists cannot exceed"):
        SearchParams(metadata_filters={"$or": [{"category": "finance"}] * 101})
