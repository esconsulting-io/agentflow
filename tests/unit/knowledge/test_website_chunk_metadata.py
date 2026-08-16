"""Website source chunk metadata contract: fetch bookkeeping stays in the crawl layer."""

import pytest

from framework.knowledge.chunking import get_document_type_config
from framework.knowledge.sources.website import WebsiteKnowledgeSource

pytestmark = pytest.mark.unit

PAGE_URL = "https://example.test/docs"


class _StubEnrichmentProcessor:
    def __init__(self, schema) -> None:  # noqa: ANN001
        self.schema = schema

    async def enrich_batch(self, batch_items):  # noqa: ANN001
        return [{"success": True, "metadata": {"enriched_topic": "documentation"}} for _ in batch_items]


@pytest.mark.asyncio
async def test_chunk_metadata_excludes_fetch_bookkeeping_and_keeps_content_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = WebsiteKnowledgeSource(
        "https://example.test",
        chunking_config=get_document_type_config("website"),
        enrichment_schema=object(),
        kb_metadata={"kb_label": "docs-kb"},
    )

    fetch_metadata = {
        "url": PAGE_URL,
        "status_code": 200,
        "content_type": "text/html",
        "content_length": 34,
        "title": "Docs Home",
        "description": "Product documentation",
        "depth": 1,
        "success": True,
        "html_extraction": {"candidate_block_count": 3, "duplicate_block_count": 0, "duplicate_block_ratio": 0.0},
    }

    async def crawl():
        return {PAGE_URL: ("Documentation body text for chunking.", fetch_metadata)}

    monkeypatch.setattr(source, "_crawl_website", crawl)

    from framework.knowledge import enrichment

    monkeypatch.setattr(enrichment, "EnrichmentProcessor", _StubEnrichmentProcessor)

    documents = [document async for document in source.load()]

    assert documents
    for document in documents:
        metadata = document.metadata
        assert metadata["url"] == PAGE_URL
        assert metadata["document_id"] == PAGE_URL
        assert metadata["title"] == "Docs Home"
        assert metadata["description"] == "Product documentation"
        assert metadata["depth"] == 1
        assert metadata["content_type"] == "text/html"
        assert metadata["content_length"] == 34
        assert metadata["enriched_topic"] == "documentation"
        assert metadata["kb_label"] == "docs-kb"
        assert "success" not in metadata
        assert "status_code" not in metadata
        assert "html_extraction" not in metadata
