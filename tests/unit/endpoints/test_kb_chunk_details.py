from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.endpoints.knowledge_bases import chunk_details
from app.endpoints.knowledge_bases.serialization import document_to_chunk
from framework.knowledge.base import Document


class _FakeVectorDB:
    def __init__(self, document: Document | None, error: Exception | None = None) -> None:
        if error is None:
            self.fetch_document_by_id = AsyncMock(return_value=document)
        else:
            self.fetch_document_by_id = AsyncMock(side_effect=error)


class _FakeKnowledgeBase:
    def __init__(self, document: Document | None, error: Exception | None = None) -> None:
        self.id = "kb-id"
        self.name = "Supplier risk policies"
        self.vector_db = _FakeVectorDB(document, error)
        self.search = AsyncMock()


def test_document_to_chunk_promotes_score_and_strips_embedding():
    chunk = document_to_chunk(
        Document(
            id="chunk-1",
            content="hello world",
            metadata={
                "score": 0.91,
                "source_file": "guide.md",
                "chunk_index": 3,
                "embedding": [0.1, 0.2],
            },
        )
    )

    assert chunk["score"] == 0.91
    assert chunk["source_file"] == "guide.md"
    assert chunk["chunk_index"] == 3
    assert "embedding" not in chunk["metadata"]


def test_document_to_chunk_adds_locator_for_website_url_without_source_metadata():
    chunk = document_to_chunk(
        Document(
            id="chunk-url",
            content="website content",
            metadata={
                "document_id": "doc-url",
                "source_file": "https://github.com/",
            },
        ),
        kb_id="kb-1",
        default_source_type="website",
    )

    assert chunk["viewer_locator"] == {
        "source": "knowledge_base",
        "kb_id": "kb-1",
        "document_id": "doc-url",
    }


def test_document_to_chunk_does_not_advertise_url_locator_for_file_kb():
    chunk = document_to_chunk(
        Document(
            id="chunk-url",
            content="uploaded content",
            metadata={
                "document_id": "doc-url",
                "source_file": "https://github.com/",
            },
        ),
        kb_id="kb-1",
        default_source_type="file",
    )

    assert "viewer_locator" not in chunk


@pytest.mark.asyncio
async def test_get_chunk_details_fetches_by_id_without_semantic_search(monkeypatch):
    doc = Document(
        id="chunk-1",
        content="answer content",
        metadata={"score": 0.88, "source_file": "faq.md"},
    )
    kb = _FakeKnowledgeBase(doc)
    ensure_connected = AsyncMock()

    monkeypatch.setattr(chunk_details, "get_authorized_kb_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(chunk_details, "ensure_kb_connected", ensure_connected)

    result = await chunk_details.get_chunk_details(
        request=SimpleNamespace(),
        knowledge_base_id="kb-id",
        chunk_id="chunk-1",
        current_user=SimpleNamespace(),
    )

    assert result.status == "found"
    assert result.chunk_id == "chunk-1"
    assert result.kb_id == "kb-id"
    assert result.kb_name == "Supplier risk policies"
    assert result.score == 0.88
    ensure_connected.assert_awaited_once_with(kb)
    kb.vector_db.fetch_document_by_id.assert_awaited_once_with("chunk-1")
    kb.search.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_chunk_details_includes_authorized_viewer_locator(monkeypatch):
    doc = Document(
        id="chunk-url",
        content="website content",
        metadata={"document_id": "doc-url", "source_file": "https://github.com/"},
    )
    kb = _FakeKnowledgeBase(doc)
    kb.id = "kb-id"
    kb.source_type = "website"

    monkeypatch.setattr(chunk_details, "get_authorized_kb_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(chunk_details, "ensure_kb_connected", AsyncMock())

    result = await chunk_details.get_chunk_details(SimpleNamespace(), "kb-id", "chunk-url", SimpleNamespace())

    assert result.viewer_locator.model_dump() == {
        "source": "knowledge_base",
        "kb_id": "kb-id",
        "document_id": "doc-url",
    }


@pytest.mark.asyncio
async def test_get_chunk_details_returns_not_found_for_missing_chunk(monkeypatch):
    kb = _FakeKnowledgeBase(None)

    monkeypatch.setattr(chunk_details, "get_authorized_kb_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(chunk_details, "ensure_kb_connected", AsyncMock())

    result = await chunk_details.get_chunk_details(
        request=SimpleNamespace(),
        knowledge_base_id="kb-id",
        chunk_id="missing",
        current_user=SimpleNamespace(),
    )

    assert result.status == "not_found"
    assert result.chunk_id == "missing"
    assert result.kb_id == "kb-id"
    assert result.kb_name == "Supplier risk policies"
    kb.search.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_chunk_details_distinguishes_fetch_errors_from_missing_chunks(monkeypatch):
    kb = _FakeKnowledgeBase(None, RuntimeError("database unavailable"))

    monkeypatch.setattr(chunk_details, "get_authorized_kb_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(chunk_details, "ensure_kb_connected", AsyncMock())

    result = await chunk_details.get_chunk_details(
        request=SimpleNamespace(),
        knowledge_base_id="kb-id",
        chunk_id="chunk-1",
        current_user=SimpleNamespace(),
    )

    assert result.status == "error"
    assert result.kb_id == "kb-id"
    assert result.kb_name == "Supplier risk policies"
    assert result.message == "Error retrieving chunk details"
    kb.search.assert_not_awaited()
