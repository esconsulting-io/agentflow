"""URL source chunk metadata contract: fetch bookkeeping stays in the fetch layer."""

import pytest

from framework.knowledge.chunking import get_document_type_config
from framework.knowledge.sources.url import UrlKnowledgeSource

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
    source = UrlKnowledgeSource(
        [PAGE_URL],
        chunking_config=get_document_type_config("url"),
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
        "keywords": "docs",
        "author": "Docs Team",
        "published_date": "",
        "html_extraction": {"candidate_block_count": 3, "duplicate_block_count": 0, "duplicate_block_ratio": 0.0},
    }

    async def fetch(_session, _url):  # noqa: ANN001
        return "Documentation body text for chunking.", fetch_metadata

    monkeypatch.setattr(source, "_fetch_url_content", fetch)

    from framework.knowledge import enrichment

    monkeypatch.setattr(enrichment, "EnrichmentProcessor", _StubEnrichmentProcessor)

    documents = [document async for document in source.load()]

    assert documents
    for document in documents:
        metadata = document.metadata
        assert metadata["url"] == PAGE_URL
        assert metadata["source_file"] == PAGE_URL
        assert metadata["title"] == "Docs Home"
        assert metadata["description"] == "Product documentation"
        assert metadata["keywords"] == "docs"
        assert metadata["author"] == "Docs Team"
        assert metadata["content_type"] == "text/html"
        assert metadata["content_length"] == 34
        assert metadata["enriched_topic"] == "documentation"
        assert metadata["kb_label"] == "docs-kb"
        assert "status_code" not in metadata
        assert "html_extraction" not in metadata
        # file_path=None: the file metadata extractor must not run on a URL
        # (it produced file_size=0 and clobbered keywords with an empty list).
        assert "file_size" not in metadata
