from __future__ import annotations

import pytest

from framework.knowledge.chunking import get_document_type_config
from framework.knowledge.sources.url_safety import UnsafeUrlError
from framework.knowledge.sources.website import WebsiteKnowledgeSource

pytestmark = pytest.mark.unit


class _Session:
    pass


class _Response:
    def __init__(self, url: str, text: str):
        self.status = 200
        self.url = url
        self.text = text
        self.headers = {"content-type": "text/html"}


def _source() -> WebsiteKnowledgeSource:
    return WebsiteKnowledgeSource(
        "https://example.test",
        chunking_config=get_document_type_config("website"),
    )


def test_should_crawl_url_preserves_start_netloc_scope() -> None:
    source = WebsiteKnowledgeSource(
        "https://example.test:8080",
        chunking_config=get_document_type_config("website"),
    )

    assert source._should_crawl_url("https://example.test:8080/docs", depth=1)
    assert source._should_crawl_url("https://www.example.test:8080/docs", depth=1)
    assert not source._should_crawl_url("https://example.test:9000/admin", depth=1)
    assert not source._should_crawl_url("https://www.example.test:9000/admin", depth=1)


def test_should_crawl_url_allows_common_www_redirect_scope() -> None:
    source = WebsiteKnowledgeSource(
        "http://example.test",
        chunking_config=get_document_type_config("website"),
    )

    assert source._should_crawl_url("https://www.example.test/docs", depth=1)
    assert source._should_crawl_url("https://www.example.test:443/docs", depth=1)
    assert not source._should_crawl_url("https://www.example.test:9000/admin", depth=1)


@pytest.mark.asyncio
async def test_seed_page_unsafe_redirect_is_propagated(monkeypatch) -> None:
    async def _allow_url(url: str) -> str:
        return url

    async def _raise_unsafe_redirect(*_args, **_kwargs):
        raise UnsafeUrlError("URL host resolves to a non-public address")

    monkeypatch.setattr("framework.knowledge.sources.website.assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr("framework.knowledge.sources.website.fetch_text_with_safe_redirects", _raise_unsafe_redirect)

    with pytest.raises(UnsafeUrlError, match="non-public"):
        await _source()._fetch_page_content(_Session(), "https://example.test", raise_unsafe=True)


@pytest.mark.asyncio
async def test_discovered_page_unsafe_redirect_is_skipped(monkeypatch) -> None:
    async def _allow_url(url: str) -> str:
        return url

    async def _raise_unsafe_redirect(*_args, **_kwargs):
        raise UnsafeUrlError("URL host resolves to a non-public address")

    monkeypatch.setattr("framework.knowledge.sources.website.assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr("framework.knowledge.sources.website.fetch_text_with_safe_redirects", _raise_unsafe_redirect)

    content, metadata = await _source()._fetch_page_content(_Session(), "https://example.test/page")

    assert content == ""
    assert metadata["success"] is False
    assert "non-public" in metadata["error"]


@pytest.mark.asyncio
async def test_crawl_uses_configured_delay_between_requests(monkeypatch) -> None:
    async def _allow_url(url: str) -> str:
        return url

    async def _fetch_page(_session, url: str, **_kwargs):
        if url.endswith("/next"):
            return _Response(
                url,
                (
                    "<html><title>Next</title><main><p>"
                    "Enough page text for extraction from the next page."
                    "</p></main></html>"
                ),
            )
        return _Response(
            url,
            """
            <html>
              <title>Home</title>
              <main>
                <p>Enough page text for extraction from the starting page.</p>
                <a href="/next">Next</a>
              </main>
            </html>
            """,
        )

    observed_delays: list[float] = []

    async def _sleep(delay: float) -> None:
        observed_delays.append(delay)

    monkeypatch.setattr("framework.knowledge.sources.website.assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr("framework.knowledge.sources.website.fetch_text_with_safe_redirects", _fetch_page)
    monkeypatch.setattr("framework.knowledge.sources.website.asyncio.sleep", _sleep)

    source = WebsiteKnowledgeSource(
        "https://example.test",
        max_depth=1,
        max_pages=2,
        delay_between_requests=0.25,
        chunking_config=get_document_type_config("website"),
    )

    await source._crawl_website()

    assert observed_delays == [0.25]
