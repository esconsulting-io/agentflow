from __future__ import annotations

from bs4 import BeautifulSoup
import pytest
from yarl import URL

from agentflow_core.document_parsing.html_text import extract_html_text
from agentflow_core.knowledge.chunking import get_document_type_config
from agentflow_core.knowledge.sources.website import WebsiteKnowledgeSource
from agentflow_core.security.url_safety import UnsafeUrlError


class _Session:
    pass


class _Response:
    def __init__(self, url: object, text: str):
        self.status = 200
        self.url = url
        self.text = text
        self.headers = {"content-type": "text/html"}


def _source() -> WebsiteKnowledgeSource:
    return WebsiteKnowledgeSource(
        "https://example.test",
        chunking_config=get_document_type_config("website"),
    )


@pytest.mark.protected_behavior("security-0529")
def test_should_crawl_url_preserves_start_netloc_scope() -> None:
    source = WebsiteKnowledgeSource(
        "https://example.test:8080",
        chunking_config=get_document_type_config("website"),
    )

    assert source._should_crawl_url("https://example.test:8080/docs", depth=1)
    assert source._should_crawl_url("https://www.example.test:8080/docs", depth=1)
    assert not source._should_crawl_url("https://example.test:9000/admin", depth=1)
    assert not source._should_crawl_url("https://www.example.test:9000/admin", depth=1)


@pytest.mark.protected_behavior("security-0528")
def test_should_crawl_url_allows_common_www_redirect_scope() -> None:
    source = WebsiteKnowledgeSource(
        "http://example.test",
        chunking_config=get_document_type_config("website"),
    )

    assert source._should_crawl_url("https://www.example.test/docs", depth=1)
    assert source._should_crawl_url("https://www.example.test:443/docs", depth=1)
    assert not source._should_crawl_url("https://www.example.test:9000/admin", depth=1)


@pytest.mark.protected_behavior("security-0526")
def test_extractor_keeps_short_meaningful_body_when_title_exists() -> None:
    text = extract_html_text(
        BeautifulSoup(
            "<html><head><title>Contact</title></head>"
            "<body><main><p>Contact our customer success team today.</p></main></body></html>",
            "html.parser",
        )
    )

    assert text == "# Contact\n\nContact our customer success team today."


@pytest.mark.protected_behavior("security-0527")
async def test_seed_page_unsafe_redirect_is_propagated(monkeypatch) -> None:
    async def _allow_url(url: str) -> str:
        return url

    async def _raise_unsafe_redirect(*_args, **_kwargs):
        raise UnsafeUrlError("URL host resolves to a non-public address")

    monkeypatch.setattr("agentflow_core.knowledge.sources.website.assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr(
        "agentflow_core.knowledge.sources.website.fetch_text_with_safe_redirects", _raise_unsafe_redirect
    )

    with pytest.raises(UnsafeUrlError, match="non-public"):
        await _source()._fetch_page_content(_Session(), "https://example.test", raise_unsafe=True)


@pytest.mark.protected_behavior("security-0525")
async def test_discovered_page_unsafe_redirect_is_skipped(monkeypatch) -> None:
    async def _allow_url(url: str) -> str:
        return url

    async def _raise_unsafe_redirect(*_args, **_kwargs):
        raise UnsafeUrlError("URL host resolves to a non-public address")

    monkeypatch.setattr("agentflow_core.knowledge.sources.website.assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr(
        "agentflow_core.knowledge.sources.website.fetch_text_with_safe_redirects", _raise_unsafe_redirect
    )

    content, metadata = await _source()._fetch_page_content(_Session(), "https://example.test/page")

    assert content == ""
    assert metadata["success"] is False
    assert "non-public" in metadata["error"]


@pytest.mark.protected_behavior("security-0524")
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

    monkeypatch.setattr("agentflow_core.knowledge.sources.website.assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr("agentflow_core.knowledge.sources.website.fetch_text_with_safe_redirects", _fetch_page)
    monkeypatch.setattr("agentflow_core.knowledge.sources.website.asyncio.sleep", _sleep)

    source = WebsiteKnowledgeSource(
        "https://example.test",
        max_depth=1,
        max_pages=2,
        delay_between_requests=0.25,
        chunking_config=get_document_type_config("website"),
    )

    await source._crawl_website()

    assert observed_delays == [0.25]


@pytest.mark.protected_behavior("security-0523")
async def test_crawl_reuses_fetched_html_for_link_discovery(monkeypatch) -> None:
    async def _allow_url(url: str) -> str:
        return url

    calls: list[str] = []

    async def _fetch_page(_session, url: str, **_kwargs):
        calls.append(url)
        if url.endswith("/pricing"):
            return _Response(
                url,
                (
                    "<html><title>Pricing</title><main><p>"
                    "Enough page text for extraction from the pricing page."
                    "</p></main></html>"
                ),
            )
        return _Response(
            url,
            """
            <html>
              <title>Home</title>
              <nav>
                <a href="/pricing?ref=nav#plans">Pricing</a>
              </nav>
              <main>
                <p>Enough page text for extraction from the starting page.</p>
              </main>
            </html>
            """,
        )

    monkeypatch.setattr("agentflow_core.knowledge.sources.website.assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr("agentflow_core.knowledge.sources.website.fetch_text_with_safe_redirects", _fetch_page)

    source = WebsiteKnowledgeSource(
        "https://example.test",
        max_depth=1,
        max_pages=2,
        delay_between_requests=0,
        chunking_config=get_document_type_config("website"),
    )

    results = await source._crawl_website()

    assert calls == [
        "https://example.test/robots.txt",
        "https://www.example.test/robots.txt",
        "https://example.test",
        "https://example.test/pricing",
    ]
    assert set(results) == {"https://example.test", "https://example.test/pricing"}
    assert all("_crawl_links" not in metadata for _, metadata in results.values())


@pytest.mark.protected_behavior("security-0522")
async def test_crawl_queues_links_when_fetched_page_has_no_main_content(monkeypatch) -> None:
    async def _allow_url(url: str) -> str:
        return url

    async def _fetch_page(_session, url: str, **_kwargs):
        if url.endswith("/pricing"):
            return _Response(
                url,
                (
                    "<html><title>Pricing</title><main><p>"
                    "Enough page text for extraction from the pricing page."
                    "</p></main></html>"
                ),
            )
        return _Response(
            url,
            """
            <html>
              <nav><a href="/pricing"></a></nav>
            </html>
            """,
        )

    monkeypatch.setattr("agentflow_core.knowledge.sources.website.assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr("agentflow_core.knowledge.sources.website.fetch_text_with_safe_redirects", _fetch_page)

    source = WebsiteKnowledgeSource(
        "https://example.test",
        max_depth=1,
        max_pages=1,
        delay_between_requests=0,
        chunking_config=get_document_type_config("website"),
    )

    results = await source._crawl_website()

    assert set(results) == {"https://example.test/pricing"}


@pytest.mark.protected_behavior("security-0521")
async def test_crawl_normalizes_response_url_objects_to_strings(monkeypatch) -> None:
    async def _allow_url(url: str) -> str:
        return url

    async def _fetch_page(_session, url: str, **_kwargs):
        return _Response(
            URL(url),
            """
            <html>
              <title>Home</title>
              <main>
                <p>Enough page text for extraction from the starting page.</p>
              </main>
            </html>
            """,
        )

    monkeypatch.setattr("agentflow_core.knowledge.sources.website.assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr("agentflow_core.knowledge.sources.website.fetch_text_with_safe_redirects", _fetch_page)

    source = WebsiteKnowledgeSource(
        "https://example.test",
        max_depth=0,
        max_pages=1,
        chunking_config=get_document_type_config("website"),
    )

    results = await source._crawl_website()

    assert set(results) == {"https://example.test"}
    assert results["https://example.test"][1]["url"] == "https://example.test"


@pytest.mark.protected_behavior("security-0520")
async def test_client_shell_uses_only_server_returned_html(monkeypatch) -> None:
    async def _allow_url(url: str) -> str:
        return url

    async def _fetch_page(_session, url: str, **_kwargs):
        return _Response(
            url,
            "<html><head><title>App</title></head><body>"
            '<div id="root"></div><script type="module" src="/assets/app.js"></script></body></html>',
        )

    monkeypatch.setattr("agentflow_core.knowledge.sources.website.assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr("agentflow_core.knowledge.sources.website.fetch_text_with_safe_redirects", _fetch_page)
    source = WebsiteKnowledgeSource(
        "https://example.test",
        max_depth=1,
        max_pages=2,
        delay_between_requests=0,
        chunking_config=get_document_type_config("website"),
    )

    results = await source._crawl_website()

    assert set(results) == {"https://example.test"}
    assert results["https://example.test"][0] == "# App"
    assert source.crawl_errors == []
