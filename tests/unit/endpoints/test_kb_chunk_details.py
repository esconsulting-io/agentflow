from agentflow_core.app.endpoints.knowledge_bases.serialization import document_to_chunk
from agentflow_core.knowledge.base import Document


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
