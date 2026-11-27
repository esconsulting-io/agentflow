from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.knowledge.kb_persistence import build_kb_cache_fingerprint
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.search_models import SearchParams
from framework.knowledge.source_files import document_id_for_source_identity
from tests.fixtures.knowledge_bases import make_knowledge_base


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
    kb = make_knowledge_base(name="kb", description="test", source_paths=[], tenant="tenant-a")
    kb._vector_db = FakeVectorDB(documents)
    kb._db_backed = True
    kb._write_source_paths = AsyncMock(return_value=kb.id)  # type: ignore[method-assign]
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
    kb._write_source_paths.assert_awaited()


@pytest.mark.asyncio
async def test_empty_replacement_removes_previous_chunks_and_persists_outcome(monkeypatch, tmp_path):
    """A stored file that yields no chunks is a skip, not an error.

    The file sources deliberately skip empty content, so zero chunks is a
    permanent property of the stored file. Reporting it as ``"error"`` made
    the durable reindex worker fail the whole job at that file on every
    retry, leaving ``needs_reindex`` set forever.
    """

    empty_file = tmp_path / "scan.txt"
    empty_file.write_text("")
    s3_key = "knowledge_bases/kb/scan.txt"
    document_id = document_id_for_source_identity(s3_key)
    kb = _kb_with_fake_vector([{"document_id": document_id, "content": "obsolete searchable content"}])
    kb._initialized = True
    # knowledge_base.py binds this at module import, so patch the consuming module.
    monkeypatch.setattr(
        "framework.knowledge.knowledge_base.get_s3_service",
        lambda _tenant: SimpleNamespace(download_kb_file=AsyncMock(return_value=str(empty_file))),
    )

    result = await kb.add_content(s3_key=s3_key, force_reprocess=True)

    assert result["status"] == "skipped_empty"
    assert result["chunk_count"] == 0
    assert result["s3_key"] == s3_key
    assert kb._vector_db.documents == []
    assert kb.source_paths == [s3_key]
    assert kb._chunkless_source_paths == {s3_key}
    kb._write_source_paths.assert_awaited_once()


def test_kb_reranker_uses_configured_model(monkeypatch):
    captured: dict[str, object] = {}

    class _FakeReranker:
        def __init__(self, *, model: str, top_n: int | None = None) -> None:
            captured["model"] = model
            captured["top_n"] = top_n

    monkeypatch.setattr("framework.knowledge.rerankers.litellm_reranker.LiteLLMReranker", _FakeReranker)

    kb = make_knowledge_base(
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
    base_kb = make_knowledge_base(
        name="kb",
        description="test",
        source_paths=["s3://bucket/doc.pdf"],
        tenant="tenant-a",
        kb_metadata={"audience": "sales"},
    )
    updated_kb = make_knowledge_base(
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
