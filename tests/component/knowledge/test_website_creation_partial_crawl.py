"""Partial website creation and refresh must publish usable pages without discarding failed-page evidence.

Exercise the real crawler, chunker, build and creation helper. Only HTTP, model,
object storage and database boundaries are replaced; no live inference is used.
"""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.knowledge.creation_runtime import rebuild_provisional_kb
from framework.knowledge.kb_persistence import build_kb_cache_fingerprint, build_kb_config_dict
from framework.knowledge.knowledge_base import KnowledgeBase, _document_id_for_source_identity
from framework.knowledge.refresh import _refresh_website
from framework.knowledge.sources.url_safety import UnsafeUrlError
from framework.knowledge.sources.website import WebsiteIngestionError

pytestmark = [pytest.mark.component, pytest.mark.asyncio]

SEED = "https://example.test/policies"
CHILD = "https://example.test/missing"


@pytest.fixture
def website_kb(monkeypatch):
    kb = KnowledgeBase(
        name="test website",
        description="Course policies",
        tenant="tenant-partial-crawl",
        source_type="website",
        source_paths=[SEED],
        chunking_strategy="recursive",
        source_config={"website": {"crawl_delay": 0}},
    )
    kb._db_backed = True
    kb._initialized = True
    kb._prepared_embedding_model = "test-embedding"
    monkeypatch.setattr(kb, "_prepare_embedding_model", AsyncMock())
    monkeypatch.setattr(kb, "_is_cache_valid", AsyncMock(return_value=False))
    embedder = SimpleNamespace(
        model="test-embedding",
        initialize=AsyncMock(),
        embed_documents=AsyncMock(side_effect=lambda texts: [[0.1] for _ in texts]),
    )
    monkeypatch.setattr(KnowledgeBase, "embedder", property(lambda _self: embedder))
    index = {"published": "Old published evidence"}

    async def replace(batches, **_kwargs):
        index.clear()
        index.update({batch.source_file: [chunk.content for chunk in batch.chunks] for batch in batches})
        return 1

    async def upsert(batches, **_kwargs):
        index.update({batch.source_file: [chunk.content for chunk in batch.chunks] for batch in batches})
        return 1

    vectors = SimpleNamespace(
        replace_all_document_chunks=AsyncMock(side_effect=replace),
        add_document_chunk_batches=AsyncMock(side_effect=upsert),
        cache_fingerprints=AsyncMock(return_value=set()),
        document_count=AsyncMock(side_effect=lambda: sum(len(chunks) for chunks in index.values())),
    )
    monkeypatch.setattr(kb, "_create_vector_db", lambda: vectors)
    monkeypatch.setattr(kb, "_upload_source_bytes", AsyncMock(return_value=f"knowledge_bases/{kb.id}/page.txt"))
    monkeypatch.setattr(kb, "_persist_extracted_source_text", AsyncMock())
    saved = []

    async def save(**kwargs):
        saved.append((deepcopy(build_kb_config_dict(kb)), kwargs))

    monkeypatch.setattr(kb, "save_to_database", save)
    return kb, index, vectors, embedder, saved


def serve(monkeypatch, *, seed_status=200, robots_disallow=False, unsafe_seed=False, links=None):
    requested = []

    async def allow(url):
        if unsafe_seed and url == SEED:
            raise UnsafeUrlError("URL host resolves to a non-public address")
        return url

    async def fetch(_session, url, **_kwargs):
        if url.endswith("robots.txt"):
            text = "User-agent: *\nDisallow: /" if robots_disallow else "User-agent: *\nAllow: /"
            return SimpleNamespace(status=200, url=url, text=text, headers={"content-type": "text/plain"})
        requested.append(url)
        status = seed_status if url == SEED else 404
        text = (
            "<html><title>Course policies</title><main><p>Guests must follow the course policies.</p>"
            + ('<a href="/missing">Missing page</a>' if links is None else links)
            + "</main></html>"
        )
        return SimpleNamespace(status=status, url=url, text=text, headers={"content-type": "text/html"})

    monkeypatch.setattr("framework.knowledge.sources.website.assert_url_fetch_allowed", allow)
    monkeypatch.setattr("framework.knowledge.sources.website.fetch_text_with_safe_redirects", fetch)
    return requested


async def test_provisional_creation_indexes_usable_page_and_persists_child_warning(website_kb, monkeypatch):
    kb, index, vectors, embedder, saved = website_kb
    index.clear()
    serve(monkeypatch)
    before = build_kb_cache_fingerprint(kb)

    assert await rebuild_provisional_kb(kb) == {_document_id_for_source_identity(SEED)}

    assert list(index) == [SEED]
    assert "Guests must follow the course policies." in "\n".join(index[SEED])
    vectors.add_document_chunk_batches.assert_awaited_once()
    embedder.embed_documents.assert_awaited_once()
    config, options = saved[0]
    assert options == {"is_active": False, "creation_ownership": None}
    crawl = config["source_config"]["website_crawl"]
    assert crawl["warning_count"] == 1
    assert crawl["warnings"] == [{"url": CHILD, "status_code": 404, "error": "HTTP 404"}]
    assert config["cache_fingerprint"] == before == build_kb_cache_fingerprint(kb)


async def test_partial_refresh_updates_good_pages_retains_failed_and_unseen_pages(website_kb, monkeypatch):
    kb, index, vectors, embedder, saved = website_kb
    index.clear()
    index.update({SEED: ["Old policies"], CHILD: ["Published missing page"], CHILD + "/child": ["Unseen child"]})
    vectors.cache_fingerprints.return_value = {build_kb_cache_fingerprint(kb)}
    serve(monkeypatch)

    result = await _refresh_website(kb, force_rebuild=True)

    assert result == {"documents_indexed": 1, "chunks_indexed": 3}
    assert "Guests must follow the course policies." in "\n".join(index[SEED])
    assert index[CHILD] == ["Published missing page"]
    assert index[CHILD + "/child"] == ["Unseen child"]
    assert kb.source_config["website_crawl"]["warning_count"] == 1
    vectors.replace_all_document_chunks.assert_not_awaited()
    vectors.add_document_chunk_batches.assert_awaited_once()


async def test_partial_refresh_rejects_changed_index_settings_before_publication(website_kb, monkeypatch):
    kb, index, vectors, embedder, saved = website_kb
    vectors.cache_fingerprints.return_value = {"old-settings"}
    serve(monkeypatch)

    with pytest.raises(ValueError, match="changed indexing settings; existing index preserved"):
        await _refresh_website(kb, force_rebuild=True)

    assert index == {"published": "Old published evidence"}
    vectors.add_document_chunk_batches.assert_not_awaited()
    embedder.embed_documents.assert_not_awaited()


@pytest.mark.parametrize(
    ("options", "error", "message"),
    [
        ({"seed_status": 404}, WebsiteIngestionError, "HTTP 404"),
        ({"robots_disallow": True}, WebsiteIngestionError, "disallows crawling"),
        ({"unsafe_seed": True}, UnsafeUrlError, "non-public"),
    ],
)
async def test_provisional_creation_keeps_fatal_seed_protections(website_kb, monkeypatch, options, error, message):
    kb, index, vectors, embedder, saved = website_kb
    serve(monkeypatch, **options)

    with pytest.raises(error, match=message):
        await rebuild_provisional_kb(kb)

    assert index == {"published": "Old published evidence"}
    vectors.replace_all_document_chunks.assert_not_awaited()
    embedder.embed_documents.assert_not_awaited()
    assert saved == []


async def test_refresh_skips_cloudflare_email_links_and_completes_without_warnings(website_kb, monkeypatch):
    """Utility links must not turn a successful content refresh into a partial crawl."""
    kb, index, vectors, embedder, saved = website_kb
    requested = serve(
        monkeypatch,
        links=(
            '<a href="/cdn-cgi/l/email-protection#1234">[email protected]</a>'
            '<a href="https://example.test/cdn-cgi/l/email-protection#5678">[email protected]</a>'
            '<a href="//example.test/cdn-cgi/l/email-protection?x=1#abcd">[email protected]</a>'
        ),
    )

    result = await _refresh_website(kb, force_rebuild=True)

    assert requested == [SEED]
    assert result == {"documents_indexed": 1, "chunks_indexed": 1}
    assert list(index) == [SEED]
    assert "Guests must follow the course policies." in "\n".join(index[SEED])
    assert kb.source_config["website_crawl"] == {"warning_count": 0, "warnings": []}
    vectors.replace_all_document_chunks.assert_awaited_once()


async def test_refresh_keeps_content_links_that_contain_cloudflare_path(website_kb, monkeypatch):
    kb, index, vectors, embedder, saved = website_kb
    content_url = "https://example.test/docs/cdn-cgi/l/email-protection"
    requested = serve(monkeypatch, links='<a href="/docs/cdn-cgi/l/email-protection">Content page</a>')

    await _refresh_website(kb, force_rebuild=True)

    assert requested == [SEED, content_url]
    assert kb.source_config["website_crawl"]["warnings"] == [
        {"url": content_url, "status_code": 404, "error": "HTTP 404"}
    ]


async def test_explicit_cloudflare_seed_still_fails_instead_of_silently_skipping(website_kb, monkeypatch):
    kb, index, vectors, embedder, saved = website_kb
    seed = "https://example.test/cdn-cgi/l/email-protection"
    kb.source_paths = [seed]
    requested = serve(monkeypatch)

    with pytest.raises(WebsiteIngestionError, match="HTTP 404"):
        await rebuild_provisional_kb(kb)

    assert requested == [seed]
    assert index == {"published": "Old published evidence"}
    embedder.embed_documents.assert_not_awaited()
    assert saved == []
