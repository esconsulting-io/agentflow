import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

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
async def test_add_content_persists_exact_local_source_identity(monkeypatch, tmp_path):
    source_path = tmp_path / "nested" / "guide.pdf"
    source_path.parent.mkdir()
    source_path.write_text("content long enough to index")

    kb = KnowledgeBase(name="kb", description="test", source_paths=[], tenant="tenant-a")
    kb._initialized = True
    kb._db_backed = True
    kb.save_to_database = AsyncMock()  # type: ignore[method-assign]
    vector_db = AsyncMock()
    vector_db.get_document_info.return_value = None
    kb._vector_db = vector_db
    embedder = AsyncMock()
    embedder.embed_documents.return_value = [[0.1]]
    kb._embedder = embedder

    class SingleDocumentSource:
        def __init__(self, **_kwargs):
            pass

        async def load(self):
            yield Document(id="source-0", content="content long enough to index", metadata={})

    monkeypatch.setattr("framework.knowledge.knowledge_base.FileKnowledgeSource", SingleDocumentSource)
    monkeypatch.setattr(kb, "_upload_local_source_object", AsyncMock(return_value="kb/source.pdf"))

    await kb.add_content(path=str(source_path))

    assert vector_db.add_document_chunks.await_args.kwargs["source_file"] == str(source_path)


@pytest.mark.asyncio
async def test_process_file_incrementally_reports_zero_chunk_file_as_skipped_empty(monkeypatch, tmp_path):
    """A stored file that yields no chunks is a skip, not an error.

    The file sources deliberately skip empty content, so zero chunks is a
    permanent property of the stored file. Reporting it as ``"error"`` made
    the durable reindex worker fail the whole job at that file on every
    retry, leaving ``needs_reindex`` set forever.
    """
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    empty_file = tmp_path / "scan.txt"
    empty_file.write_text("")
    kb = _kb_with_fake_vector()
    kb._initialized = True
    # knowledge_base.py binds these at module import, so patch the consuming module.
    monkeypatch.setattr("framework.knowledge.knowledge_base.get_current_tenant", MagicMock(return_value="tenant-a"))
    monkeypatch.setattr(
        "framework.knowledge.knowledge_base.get_s3_service",
        lambda _tenant: SimpleNamespace(download_kb_file=AsyncMock(return_value=str(empty_file))),
    )

    result = await kb.process_file_incrementally("knowledge_bases/kb/scan.txt", force_reprocess=True)

    assert result["status"] == "skipped_empty"
    assert result["chunk_count"] == 0
    assert result["s3_key"] == "knowledge_bases/kb/scan.txt"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("existing_info", "cleanup_error", "expect_delete"),
    [
        (None, None, True),
        (None, RuntimeError("S3 delete failed"), True),
        ({"file_hash": "previous", "s3_key": "knowledge_bases/kb-id/source.txt"}, None, False),
    ],
)
async def test_add_content_compensates_new_source_without_deleting_existing_source(
    monkeypatch,
    tmp_path,
    existing_info,
    cleanup_error,
    expect_delete,
):
    source_path = tmp_path / "source.txt"
    source_path.write_text("content long enough to index")
    kb = KnowledgeBase(name="kb", description="test", source_paths=[], tenant="tenant-a")
    kb._initialized = True
    kb._db_backed = True

    class SingleDocumentSource:
        def __init__(self, **_kwargs):
            pass

        async def load(self):
            yield Document(id="source-0", content="content long enough to index", metadata={})

    vector_db = AsyncMock()
    vector_db.get_document_info.return_value = existing_info
    vector_db.add_document_chunks.side_effect = RuntimeError("vector write failed")
    embedder = AsyncMock()
    embedder.embed_documents.return_value = [[0.1]]
    s3_service = AsyncMock()
    if cleanup_error is not None:
        s3_service.delete_file.side_effect = cleanup_error

    kb._vector_db = vector_db
    kb._embedder = embedder
    monkeypatch.setattr(
        "framework.knowledge.sources.file.FileKnowledgeSource",
        SingleDocumentSource,
    )
    monkeypatch.setattr(
        kb,
        "_upload_local_source_object",
        AsyncMock(return_value="knowledge_bases/kb-id/source.txt"),
    )
    monkeypatch.setattr("framework.knowledge.knowledge_base.get_s3_service", lambda _tenant: s3_service)

    with pytest.raises(RuntimeError, match="vector write failed"):
        await kb.add_content(path=str(source_path))

    if expect_delete:
        s3_service.delete_file.assert_awaited_once_with("knowledge_bases/kb-id/source.txt")
    else:
        s3_service.delete_file.assert_not_awaited()
    assert kb.source_paths == []


@pytest.mark.asyncio
async def test_kb_search_applies_top_level_timeout(monkeypatch):
    kb = KnowledgeBase(name="kb", description="test", source_paths=[], tenant="tenant-a")

    async def slow_search(*_args, **_kwargs):
        await asyncio.sleep(0.05)

    monkeypatch.setattr("framework.knowledge.knowledge_base.get_performance_constant", lambda *_args: 0.001)
    monkeypatch.setattr("framework.knowledge.search_orchestrator.SearchOrchestrator.search", slow_search)

    with pytest.raises(SearchError, match="timed out"):
        await kb.search("slow", params=SearchParams())


@pytest.mark.asyncio
async def test_kb_search_marks_retrieval_span_on_failure_and_closes_without_traceback(monkeypatch):
    kb = _kb_with_fake_vector()
    span = SimpleNamespace(error=0, tags={})
    operations: list[str] = []

    def set_tags(tags):
        operations.append("mark")
        span.tags.update(tags)

    span.set_tags = set_tags

    def close():
        operations.append("close")

    llmobs_handle = SimpleNamespace(span=span, annotate=Mock(), close=close)

    async def failed_search(*_args, **_kwargs):
        raise RuntimeError("provider failed api_key=sk-live-kb-secret")

    monkeypatch.setattr(
        "framework.knowledge.knowledge_base.start_llmobs_span",
        lambda *_args, **_kwargs: llmobs_handle,
    )
    monkeypatch.setattr("framework.knowledge.knowledge_base.SearchOrchestrator.search", failed_search)

    with pytest.raises(RuntimeError, match="provider failed"):
        await kb._search_impl("pricing", params=SearchParams())

    assert span.error == 1
    assert operations == ["mark", "close"]
    assert "sk-live-kb-secret" not in span.tags["error.message"]
    assert "Traceback" not in span.tags["error.message"]
    llmobs_handle.annotate.assert_not_called()


@pytest.mark.asyncio
async def test_kb_search_closes_retrieval_span_without_marking_cancellation(monkeypatch):
    kb = _kb_with_fake_vector()
    span = SimpleNamespace(error=0, tags={})
    operations: list[str] = []

    def set_tags(tags):
        operations.append("mark")
        span.tags.update(tags)

    span.set_tags = set_tags

    def close():
        operations.append("close")

    llmobs_handle = SimpleNamespace(span=span, annotate=Mock(), close=close)

    async def cancelled_search(*_args, **_kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(
        "framework.knowledge.knowledge_base.start_llmobs_span",
        lambda *_args, **_kwargs: llmobs_handle,
    )
    monkeypatch.setattr("framework.knowledge.knowledge_base.SearchOrchestrator.search", cancelled_search)

    with pytest.raises(asyncio.CancelledError):
        await kb._search_impl("pricing", params=SearchParams())

    assert span.error == 0
    assert operations == ["close"]
    llmobs_handle.annotate.assert_not_called()


@pytest.mark.asyncio
async def test_explicit_rerank_fails_before_initialization_without_a_reranker():
    kb = KnowledgeBase(name="kb", description="test", source_paths=[], tenant="tenant-a")

    with pytest.raises(SearchError, match="rerank=True requested"):
        await kb.search("rerank", params=SearchParams(search_type="keyword", rerank=True))

    assert kb._initialized is False
    assert kb._vector_db is None


@pytest.mark.asyncio
async def test_multi_kb_timeout_includes_initialization(monkeypatch):
    initialization_modes: list[bool] = []

    class SlowInitKB:
        id = "kb-id"
        name = "slow-kb"
        _initialized = False

        async def initialize(self, *, load_source: bool = True):
            initialization_modes.append(load_source)
            await asyncio.sleep(0.05)

        async def search(self, **_kwargs):
            return [Document(id="doc", content="content", metadata={"score": 1.0})]

    monkeypatch.setattr("framework.knowledge.multi_kb_search._get_kb_search_timeout", lambda: 0.001)

    with pytest.raises(asyncio.TimeoutError, match="timed out"):
        await search_multiple_kbs(knowledge_bases=[SlowInitKB()], params=SearchParams(query="q"), limit=1)

    assert initialization_modes == [False]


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
async def test_reranking_honors_top_k_above_reranker_top_n():
    """``reranker_top_n`` is a floor, not a ceiling: a caller requesting more
    than the KB default must still receive up to ``top_k`` results. A reranker
    enabled KB must not silently cap below a rerank-disabled KB."""

    class _CapturingReranker:
        def __init__(self) -> None:
            self.top_n: int | None = None

        async def rerank(self, query: str, documents: list[Document], top_n: int | None = None) -> list[Document]:
            self.top_n = top_n
            return documents[:top_n] if top_n is not None else documents

    kb = KnowledgeBase(name="kb", description="test", source_paths=[], reranker_model="reranker", tenant="tenant-a")
    assert kb.reranker_top_n == 10  # KB default — the floor we must exceed
    reranker = _CapturingReranker()
    kb._reranker = reranker

    processor = ResultProcessor(kb)
    search_results = [
        SearchResult(
            document=Document(id=f"doc{i}", content=f"content {i}", metadata={"source": "semantic"}),
            score=1.0 - i / 100.0,
            source_query="q",
            source_type="semantic",
        )
        for i in range(15)
    ]

    docs = await processor.process_results(
        search_results,
        SearchParams(top_k=15),
        processed_query=ProcessedQuery(original_query="q", processed_query="q"),
    )

    assert reranker.top_n == 15
    assert len(docs) == 15


@pytest.mark.asyncio
async def test_reranking_floor_holds_when_top_k_below_reranker_top_n():
    """Inverse of the above: when ``top_k < reranker_top_n`` the floor still
    applies — rerank receives ``max(top_k, reranker_top_n)`` so the reranker
    scores the full floor's worth of candidates and never under-returns the
    final ``top_k`` slice."""

    class _CapturingReranker:
        def __init__(self) -> None:
            self.top_n: int | None = None

        async def rerank(self, query: str, documents: list[Document], top_n: int | None = None) -> list[Document]:
            self.top_n = top_n
            return documents[:top_n] if top_n is not None else documents

    kb = KnowledgeBase(name="kb", description="test", source_paths=[], reranker_model="reranker", tenant="tenant-a")
    assert kb.reranker_top_n == 10  # KB default — the floor, larger than top_k below
    reranker = _CapturingReranker()
    kb._reranker = reranker

    processor = ResultProcessor(kb)
    search_results = [
        SearchResult(
            document=Document(id=f"doc{i}", content=f"content {i}", metadata={"source": "semantic"}),
            score=1.0 - i / 100.0,
            source_query="q",
            source_type="semantic",
        )
        for i in range(15)
    ]

    docs = await processor.process_results(
        search_results,
        SearchParams(top_k=3),
        processed_query=ProcessedQuery(original_query="q", processed_query="q"),
    )

    # Floor applies: rerank scores max(3, 10) = 10 candidates, then the final
    # top_k=3 slice is taken — not shrunk to 3 at the rerank layer.
    assert reranker.top_n == 10
    assert len(docs) == 3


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


@pytest.mark.asyncio
async def test_kb_search_filters_managed_files_before_returning_chat_evidence(monkeypatch):
    kb = KnowledgeBase(name="kb", description="test", source_paths=[], tenant="tenant-a")
    blocked = Document(
        id="chunk-blocked",
        content="blocked content",
        metadata={"score": 1.0, "document_id": "doc-blocked", "source_file": "blocked.md"},
    )
    allowed = Document(
        id="chunk-allowed",
        content="allowed content",
        metadata={"score": 0.9, "document_id": "doc-allowed", "source_file": "allowed.md"},
    )

    async def _keyword_response(_self, params):
        return SearchResponse(
            results=[blocked, allowed],
            total_found=2,
            search_time_ms=1.0,
            query_processing=ProcessedQuery(original_query=params.query, processed_query=params.query),
            query_embedding=None,
        )

    monkeypatch.setattr("framework.knowledge.search_orchestrator.SearchOrchestrator.search", _keyword_response)
    monkeypatch.setattr("framework.knowledge.knowledge_base.get_auth_principal", lambda: object())
    monkeypatch.setattr(
        "framework.knowledge.knowledge_base.runtime_managed_file_is_enabled",
        lambda _principal, *, document_id, **_kwargs: document_id != "doc-blocked",
    )

    results = await kb._search_impl("pricing", params=SearchParams(search_type="keyword"))

    assert [document.id for document in results] == ["chunk-allowed"]


@pytest.mark.asyncio
async def test_kb_search_pushes_canonical_managed_file_denial_before_top_k(monkeypatch):
    kb = KnowledgeBase(name="kb", description="test", source_paths=[], tenant="tenant-a")
    kb._id = "kb-1"
    captured_filters = None

    async def _keyword_response(_self, params):
        nonlocal captured_filters
        captured_filters = params.metadata_filters
        return SearchResponse(
            results=[
                Document(
                    id="chunk-allowed",
                    content="allowed content",
                    metadata={"score": 0.9, "document_id": "doc-allowed"},
                )
            ],
            total_found=1,
            search_time_ms=1.0,
            query_processing=ProcessedQuery(original_query=params.query, processed_query=params.query),
            query_embedding=None,
        )

    monkeypatch.setattr("framework.knowledge.search_orchestrator.SearchOrchestrator.search", _keyword_response)
    monkeypatch.setattr("framework.knowledge.knowledge_base.get_auth_principal", lambda: object())
    monkeypatch.setattr(
        "framework.knowledge.knowledge_base.runtime_denied_managed_file_document_ids",
        lambda _principal, *, kb_id: ["doc-blocked"] if kb_id == "kb-1" else [],
    )
    monkeypatch.setattr(
        "framework.knowledge.knowledge_base.runtime_managed_file_is_enabled",
        lambda *_args, **_kwargs: True,
    )

    results = await kb._search_impl("pricing", params=SearchParams(search_type="keyword", top_k=1))

    assert captured_filters == {
        "$or": [
            {"document_id": {"$exists": False}},
            {"document_id": {"$nin": ["doc-blocked"]}},
        ]
    }
    assert [document.id for document in results] == ["chunk-allowed"]


@pytest.mark.asyncio
async def test_kb_search_pushes_legacy_file_alias_denial_before_top_k(monkeypatch):
    kb = KnowledgeBase(name="kb", description="test", source_paths=[], tenant="tenant-a")
    captured_filters = None

    async def _keyword_response(_self, params):
        nonlocal captured_filters
        captured_filters = params.metadata_filters
        return SearchResponse(
            results=[Document(id="chunk-allowed", content="allowed", metadata={"document_id": "doc-allowed"})],
            total_found=1,
            search_time_ms=1.0,
            query_processing=ProcessedQuery(original_query=params.query, processed_query=params.query),
            query_embedding=None,
        )

    monkeypatch.setattr("framework.knowledge.search_orchestrator.SearchOrchestrator.search", _keyword_response)
    monkeypatch.setattr("framework.knowledge.knowledge_base.get_auth_principal", lambda: object())
    monkeypatch.setattr(
        "framework.knowledge.knowledge_base.runtime_denied_managed_file_document_ids",
        lambda *_args, **_kwargs: ["legacy-file.md"],
    )
    monkeypatch.setattr(
        "framework.knowledge.knowledge_base.runtime_denied_managed_file_names",
        lambda *_args, **_kwargs: ["legacy-file.md"],
    )
    monkeypatch.setattr(
        "framework.knowledge.knowledge_base.runtime_managed_file_is_enabled",
        lambda *_args, **_kwargs: True,
    )

    results = await kb._search_impl("pricing", params=SearchParams(search_type="keyword", top_k=1))

    assert captured_filters == {
        "$and": [
            {
                "$or": [
                    {"document_id": {"$exists": False}},
                    {"document_id": {"$nin": ["legacy-file.md"]}},
                ]
            },
            {
                "$or": [
                    {"source_file": {"$exists": False}},
                    {"source_file": {"$nin": ["legacy-file.md"]}},
                ]
            },
            {
                "$or": [
                    {"filename": {"$exists": False}},
                    {"filename": {"$nin": ["legacy-file.md"]}},
                ]
            },
        ]
    }
    from framework.knowledge.mixins.metadata_filtering import MetadataFilterMixin
    from framework.knowledge.vectordb.pgvector_db import PGVectorDB

    matcher = MetadataFilterMixin()
    assert matcher.matches_metadata_filters({"document_id": "doc-allowed"}, captured_filters) is True
    assert matcher.matches_metadata_filters({"source_file": "legacy-file.md"}, captured_filters) is False
    sql, params = PGVectorDB(dsn="postgresql://test", kb_id="kb-1")._compile_filters(captured_filters)
    assert "NOT (chunk_metadata ? 'source_file')" in sql
    assert "NOT (chunk_metadata ? 'filename')" in sql
    assert params == ["legacy-file.md", "legacy-file.md", "legacy-file.md"]
    assert [document.id for document in results] == ["chunk-allowed"]


@pytest.mark.asyncio
async def test_hybrid_search_does_not_reorder_branch_fused_results_with_mmr(monkeypatch):
    kb = KnowledgeBase(name="kb", description="test", source_paths=[], tenant="tenant-a")
    kb._embedder = AsyncMock()
    kb._attach_stored_embeddings = AsyncMock(  # type: ignore[method-assign]
        side_effect=AssertionError("hybrid search must not attach embeddings for MMR")
    )
    exact_lexical = Document(
        id="lexical",
        content="exact policy phrase",
        metadata={"score": 0.03, "source": "keyword"},
    )
    semantic = Document(
        id="semantic",
        content="general policy context",
        metadata={"score": 0.02, "source": "semantic"},
    )

    async def _hybrid_response(_self, params):
        return SearchResponse(
            results=[exact_lexical, semantic],
            total_found=2,
            search_time_ms=1.0,
            query_processing=ProcessedQuery(original_query=params.query, processed_query=params.query),
            query_embedding=[1.0, 0.0],
        )

    monkeypatch.setattr("framework.knowledge.search_orchestrator.SearchOrchestrator.search", _hybrid_response)

    results = await kb._search_impl("exact policy phrase", params=SearchParams(search_type="hybrid", enable_mmr=True))

    assert [document.id for document in results] == ["lexical", "semantic"]
    kb._attach_stored_embeddings.assert_not_awaited()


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


@pytest.mark.asyncio
async def test_process_file_incrementally_raises_without_tenant_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing tenant context is a caller-contract violation, not a domain
    outcome — it must raise instead of returning a status dict callers may
    forget to inspect."""
    kb = KnowledgeBase(name="kb", description="test", source_paths=[], tenant="tenant-a")
    monkeypatch.setattr("framework.database.connection.get_current_tenant", lambda: None)

    with pytest.raises(RuntimeError, match="Tenant context required"):
        await kb.process_file_incrementally("knowledge_bases/kb/file.pdf")
