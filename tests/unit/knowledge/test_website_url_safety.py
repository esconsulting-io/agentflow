from __future__ import annotations

from bs4 import BeautifulSoup
import pytest
from yarl import URL

from framework.knowledge.chunking import get_document_type_config
from framework.knowledge.sources.browserless import RenderedPage, WebsiteRendererUnavailableError
from framework.knowledge.sources.url_safety import UnsafeUrlError
from framework.knowledge.sources.website import WebsiteIngestionError, WebsiteKnowledgeSource

pytestmark = pytest.mark.unit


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


def test_content_assessment_rejects_title_only_vite_shell() -> None:
    source = _source()
    soup = BeautifulSoup(
        """
        <html>
          <head><title>Syncly | AI-Native Customer Success at Scale</title></head>
          <body><div id="root"></div><script type="module" src="/assets/index.js"></script></body>
        </html>
        """,
        "html.parser",
    )

    assessment, reason = source._assess_content(soup)

    assert assessment.value == "render_required"
    assert reason == "empty_app_mount"


def test_content_assessment_accepts_short_meaningful_static_page() -> None:
    assessment, reason = _source()._assess_content(
        BeautifulSoup(
            "<html><body><main><p>Contact our customer success team today.</p></main></body></html>",
            "html.parser",
        )
    )

    assert assessment.value == "sufficient"
    assert reason == "substantive_body"


def test_content_assessment_does_not_use_a_minimum_body_length() -> None:
    assessment, reason = _source()._assess_content(
        BeautifulSoup("<html><body><main><p>Open.</p></main></body></html>", "html.parser")
    )

    assert assessment.value == "sufficient"
    assert reason == "substantive_body"


def test_content_assessment_accepts_plain_body_text_without_structural_blocks() -> None:
    assessment, reason = _source()._assess_content(
        BeautifulSoup("<html><body>Plain but meaningful contact information.</body></html>", "html.parser")
    )

    assert assessment.value == "sufficient"
    assert reason == "substantive_body"


def test_content_assessment_rejects_metadata_only_html() -> None:
    assessment, reason = _source()._assess_content(
        BeautifulSoup(
            '<html><head><title>Title only</title><meta name="description" content="Description only"></head></html>',
            "html.parser",
        )
    )

    assert assessment.value == "insufficient"
    assert reason == "no_substantive_body"


def test_extractor_keeps_short_meaningful_body_when_title_exists() -> None:
    content, _metrics = _source()._extract_main_content(
        BeautifulSoup(
            "<html><head><title>Contact</title></head>"
            "<body><main><p>Contact our customer success team today.</p></main></body></html>",
            "html.parser",
        ),
        "https://example.test",
    )

    assert content == "# Contact\n\nContact our customer success team today."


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


@pytest.mark.asyncio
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

    monkeypatch.setattr("framework.knowledge.sources.website.assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr("framework.knowledge.sources.website.fetch_text_with_safe_redirects", _fetch_page)

    source = WebsiteKnowledgeSource(
        "https://example.test",
        max_depth=1,
        max_pages=2,
        delay_between_requests=0,
        chunking_config=get_document_type_config("website"),
    )

    results = await source._crawl_website()

    assert calls == ["https://example.test", "https://example.test/pricing"]
    assert set(results) == {"https://example.test", "https://example.test/pricing"}
    assert all("_crawl_links" not in metadata for _, metadata in results.values())


@pytest.mark.asyncio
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

    monkeypatch.setattr("framework.knowledge.sources.website.assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr("framework.knowledge.sources.website.fetch_text_with_safe_redirects", _fetch_page)

    source = WebsiteKnowledgeSource(
        "https://example.test",
        max_depth=1,
        max_pages=1,
        delay_between_requests=0,
        chunking_config=get_document_type_config("website"),
    )

    results = await source._crawl_website()

    assert set(results) == {"https://example.test/pricing"}


@pytest.mark.asyncio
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

    monkeypatch.setattr("framework.knowledge.sources.website.assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr("framework.knowledge.sources.website.fetch_text_with_safe_redirects", _fetch_page)

    source = WebsiteKnowledgeSource(
        "https://example.test",
        max_depth=0,
        max_pages=1,
        chunking_config=get_document_type_config("website"),
    )

    results = await source._crawl_website()

    assert set(results) == {"https://example.test"}
    assert results["https://example.test"][1]["url"] == "https://example.test"


@pytest.mark.asyncio
async def test_static_content_bypasses_renderer(monkeypatch) -> None:
    async def _allow_url(url: str) -> str:
        return url

    async def _fetch_page(_session, url: str, **_kwargs):
        return _Response(
            url, "<html><body><main><p>Static content that is already meaningful.</p></main></body></html>"
        )

    def _fail_renderer_construction():
        raise AssertionError("renderer should not be constructed")

    monkeypatch.setattr("framework.knowledge.sources.website.assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr("framework.knowledge.sources.website.fetch_text_with_safe_redirects", _fetch_page)
    monkeypatch.setattr(
        "framework.knowledge.sources.website.BrowserlessRenderer.from_settings",
        _fail_renderer_construction,
    )
    source = WebsiteKnowledgeSource(
        "https://example.test",
        max_depth=0,
        max_pages=1,
        chunking_config=get_document_type_config("website"),
    )

    results = await source._crawl_website()

    assert results["https://example.test"][1]["fetch_mode"] == "static"


@pytest.mark.asyncio
async def test_client_shell_uses_rendered_html_and_discovers_links(monkeypatch) -> None:
    async def _allow_url(url: str) -> str:
        return url

    async def _fetch_page(_session, url: str, **_kwargs):
        if url.endswith("/pricing"):
            return _Response(
                url,
                "<html><body><main><p>Pricing details rendered as a normal static page.</p></main></body></html>",
            )
        return _Response(
            url,
            "<html><head><title>App</title></head><body>"
            '<div id="root"></div><script type="module"></script></body></html>',
        )

    class _Renderer:
        calls: list[str] = []

        async def render(self, url: str, **_kwargs):
            self.calls.append(url)
            return RenderedPage(
                html=(
                    "<html><head><title>App</title></head><body><main>"
                    "<p>Rendered customer success content is available here.</p>"
                    '<a href="/pricing">Pricing</a></main></body></html>'
                ),
                final_url=url,
                target_ip="93.184.216.34",
                target_status=200,
                duration_seconds=0.1,
            )

    renderer = _Renderer()
    monkeypatch.setattr("framework.knowledge.sources.website.assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr("framework.knowledge.sources.website.fetch_text_with_safe_redirects", _fetch_page)
    source = WebsiteKnowledgeSource(
        "https://example.test",
        max_depth=1,
        max_pages=2,
        delay_between_requests=0,
        renderer=renderer,
        chunking_config=get_document_type_config("website"),
    )

    results = await source._crawl_website()

    assert renderer.calls == ["https://example.test"]
    assert set(results) == {"https://example.test", "https://example.test/pricing"}
    assert results["https://example.test"][1]["fetch_mode"] == "rendered"
    assert results["https://example.test"][1]["render_fallback_reason"] == "empty_app_mount"


@pytest.mark.asyncio
async def test_renderer_failure_leaves_no_title_only_document(monkeypatch) -> None:
    async def _allow_url(url: str) -> str:
        return url

    async def _fetch_page(_session, url: str, **_kwargs):
        return _Response(
            url,
            "<html><head><title>App</title></head><body>"
            '<div id="root"></div><script type="module"></script></body></html>',
        )

    class _Renderer:
        async def render(self, *_args, **_kwargs):
            raise WebsiteRendererUnavailableError("JavaScript rendering is not configured")

    log_calls: list[tuple[str, dict | None]] = []
    monkeypatch.setattr("framework.knowledge.sources.website.assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr("framework.knowledge.sources.website.fetch_text_with_safe_redirects", _fetch_page)
    monkeypatch.setattr(
        "framework.knowledge.sources.website.logger.info",
        lambda message, *, extra=None: log_calls.append((message, extra)),
    )
    source = WebsiteKnowledgeSource(
        "https://example.test",
        renderer=_Renderer(),
        chunking_config=get_document_type_config("website"),
    )

    with pytest.raises(WebsiteIngestionError, match="not configured"):
        _ = [document async for document in source.load()]

    summary = next(extra for _, extra in log_calls if extra and extra.get("event") == "knowledge.website.crawl_summary")
    assert summary["data"] == {
        "static_pages": 0,
        "rendered_pages": 0,
        "crawl_errors": 1,
        "substantive_pages": 0,
    }


@pytest.mark.asyncio
async def test_render_fallback_metric_includes_bounded_reason(monkeypatch) -> None:
    async def _allow_url(url: str) -> str:
        return url

    async def _fetch_page(_session, url: str, **_kwargs):
        return _Response(
            url,
            "<html><head><title>App</title></head><body>"
            '<div id="root"></div><script type="module"></script></body></html>',
        )

    class _Renderer:
        async def render(self, url: str, **_kwargs):
            return RenderedPage(
                html="<html><body><main><p>Rendered content is substantive and indexable.</p></main></body></html>",
                final_url=url,
                target_ip="93.184.216.34",
                target_status=200,
                duration_seconds=0.1,
            )

    counters: list[tuple[str, list[str] | None]] = []
    monkeypatch.setattr("framework.knowledge.sources.website.assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr("framework.knowledge.sources.website.fetch_text_with_safe_redirects", _fetch_page)
    monkeypatch.setattr(
        "framework.knowledge.sources.website.safe_increment",
        lambda metric, tags=None: counters.append((metric, tags)),
    )
    source = WebsiteKnowledgeSource(
        "https://example.test",
        max_depth=0,
        max_pages=1,
        renderer=_Renderer(),
        chunking_config=get_document_type_config("website"),
    )

    await source._crawl_website()

    assert counters == [
        ("knowledge.website.fetch", ["outcome:fallback_requested", "reason:empty_app_mount"]),
        ("knowledge.website.fetch", ["outcome:rendered_success"]),
    ]


@pytest.mark.asyncio
async def test_discovered_page_render_failure_preserves_usable_seed(monkeypatch) -> None:
    async def _allow_url(url: str) -> str:
        return url

    async def _fetch_page(_session, url: str, **_kwargs):
        if url.endswith("/app"):
            return _Response(
                url,
                '<html><body><div id="root"></div><script type="module"></script>'
                '<a href="/contact">Contact</a></body></html>',
            )
        if url.endswith("/contact"):
            return _Response(url, "<html><body><main><p>Contact the customer success team.</p></main></body></html>")
        return _Response(
            url,
            "<html><body><main><p>Useful static seed content for indexing.</p>"
            '<a href="/app">App</a></main></body></html>',
        )

    class _Renderer:
        async def render(self, *_args, **_kwargs):
            raise WebsiteRendererUnavailableError("Website renderer temporarily unavailable")

    monkeypatch.setattr("framework.knowledge.sources.website.assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr("framework.knowledge.sources.website.fetch_text_with_safe_redirects", _fetch_page)
    source = WebsiteKnowledgeSource(
        "https://example.test",
        max_depth=2,
        max_pages=3,
        delay_between_requests=0,
        renderer=_Renderer(),
        chunking_config=get_document_type_config("website"),
    )

    results = await source._crawl_website()

    assert set(results) == {"https://example.test", "https://example.test/contact"}
    assert source.crawl_errors == [
        {
            "url": "https://example.test/app",
            "status_code": 0,
            "error": "Website renderer temporarily unavailable",
        }
    ]
