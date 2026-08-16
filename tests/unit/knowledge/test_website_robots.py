"""Website crawler robots.txt compliance: disallow rules, seed refusal, and crawl-delay."""

from __future__ import annotations

import logging

import pytest

from framework.knowledge.chunking import get_document_type_config
from framework.knowledge.sources import website
from framework.knowledge.sources.website import (
    MAX_CRAWL_DELAY_SECONDS,
    WebsiteIngestionError,
    WebsiteKnowledgeSource,
)

pytestmark = pytest.mark.unit

SEED_HTML = """
<html>
  <title>Home</title>
  <main>
    <p>Enough page text for extraction from the starting page.</p>
    <a href="/private/x">Private</a>
    <a href="/pricing">Pricing</a>
  </main>
</html>
"""

PAGE_HTML = "<html><title>Page</title><main><p>Enough page text for extraction from this page.</p></main></html>"


class _Response:
    def __init__(self, url: str, text: str, status: int = 200):
        self.status = status
        self.url = url
        self.text = text
        self.headers = {"content-type": "text/plain" if url.endswith("/robots.txt") else "text/html"}


def _source(
    delay_between_requests: float = 0.0,
    max_pages: int = 5,
    max_robots_crawl_delay: float = MAX_CRAWL_DELAY_SECONDS,
) -> WebsiteKnowledgeSource:
    return WebsiteKnowledgeSource(
        "https://example.test",
        chunking_config=get_document_type_config("website"),
        max_depth=1,
        max_pages=max_pages,
        delay_between_requests=delay_between_requests,
        max_robots_crawl_delay=max_robots_crawl_delay,
    )


def _stub_fetch(monkeypatch: pytest.MonkeyPatch, robots_body: str | None, calls: list[str]) -> None:
    """Route page/robots fetches through the crawler's safe-fetch seam.

    ``robots_body=None`` serves HTTP 404 for robots.txt.
    """

    async def _allow_url(url: str) -> str:
        return url

    async def _fetch(_session, url: str, **_kwargs):
        calls.append(url)
        if url.endswith("/robots.txt"):
            if robots_body is None:
                return _Response(url, "", status=404)
            return _Response(url, robots_body)
        return _Response(url, SEED_HTML if url == "https://example.test" else PAGE_HTML)

    monkeypatch.setattr("framework.knowledge.sources.website.assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr("framework.knowledge.sources.website.fetch_text_with_safe_redirects", _fetch)


@pytest.mark.asyncio
async def test_robots_disallowed_path_is_not_fetched(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _stub_fetch(monkeypatch, "User-agent: *\nDisallow: /private/\n", calls)

    results = await _source()._crawl_website()

    assert "https://example.test/private/x" not in calls
    assert set(results) == {"https://example.test", "https://example.test/pricing"}


@pytest.mark.asyncio
async def test_robots_disallowed_seed_fails_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _stub_fetch(monkeypatch, "User-agent: *\nDisallow: /\n", calls)

    with pytest.raises(WebsiteIngestionError, match="robots.txt"):
        await _source()._crawl_website()

    assert [url for url in calls if not url.endswith("/robots.txt")] == []


class _CaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.mark.asyncio
async def test_robots_fetch_outcome_reaches_log_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """robots.txt compliance must be observable: the fetch-outcome INFO record has to
    reach the framework logger's own handlers. A bare ``logging.getLogger(__name__)``
    module logger fails this — under the app's logging config only ``uvicorn.*``
    loggers get handlers, so the module logger inherits the root WARNING level and
    its INFO records are dropped before any handler sees them."""
    calls: list[str] = []
    _stub_fetch(monkeypatch, None, calls)

    emitting_logger = website.logger.logger  # stdlib logger owned by the framework EnhancedLogger
    capture = _CaptureHandler()
    emitting_logger.addHandler(capture)
    try:
        await _source()._crawl_website()
    finally:
        emitting_logger.removeHandler(capture)

    robots_records = [r for r in capture.records if "robots.txt" in r.getMessage()]
    assert robots_records, "robots.txt fetch outcome never reached the log stream"
    assert robots_records[0].levelno == logging.INFO
    # The logger must surface INFO through its own handlers; nothing upstream would.
    assert emitting_logger.isEnabledFor(logging.INFO)
    assert [h for h in emitting_logger.handlers if h is not capture]


@pytest.mark.asyncio
async def test_robots_missing_allows_crawl(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _stub_fetch(monkeypatch, None, calls)

    results = await _source()._crawl_website()

    assert set(results) == {
        "https://example.test",
        "https://example.test/private/x",
        "https://example.test/pricing",
    }


@pytest.mark.parametrize(
    ("robots_delay", "configured_delay", "max_robots_delay", "expected_delay"),
    [
        (30, 1.0, MAX_CRAWL_DELAY_SECONDS, 10.0),  # robots delay clamps to the crawl cap
        (3, 1.0, MAX_CRAWL_DELAY_SECONDS, 3.0),  # robots delay raises the configured pacing
        (3, 5.0, MAX_CRAWL_DELAY_SECONDS, 5.0),  # configured pacing above robots delay wins
        (30, 1.0, 1.0, 1.0),  # preview-style cap bounds the robots contribution
    ],
)
@pytest.mark.asyncio
async def test_robots_crawl_delay_raises_and_caps_request_pacing(
    monkeypatch: pytest.MonkeyPatch,
    robots_delay: int,
    configured_delay: float,
    max_robots_delay: float,
    expected_delay: float,
) -> None:
    calls: list[str] = []
    _stub_fetch(monkeypatch, f"User-agent: *\nCrawl-delay: {robots_delay}\n", calls)

    observed_delays: list[float] = []

    async def _sleep(delay: float) -> None:
        observed_delays.append(delay)

    monkeypatch.setattr("framework.knowledge.sources.website.asyncio.sleep", _sleep)

    await _source(
        delay_between_requests=configured_delay,
        max_robots_crawl_delay=max_robots_delay,
    )._crawl_website()

    assert observed_delays
    assert set(observed_delays) == {expected_delay}


@pytest.mark.asyncio
async def test_robots_agent_specific_rules_override_wildcard(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _stub_fetch(
        monkeypatch,
        "User-agent: AgentFlowBot\nDisallow: /private/\n\nUser-agent: *\nAllow: /\n",
        calls,
    )

    results = await _source()._crawl_website()

    assert "https://example.test/private/x" not in calls
    assert set(results) == {"https://example.test", "https://example.test/pricing"}
