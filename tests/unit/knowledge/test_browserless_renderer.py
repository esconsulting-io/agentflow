from __future__ import annotations

import asyncio

import httpx
import pytest

from framework.knowledge.sources.browserless import (
    BrowserlessRenderer,
    RenderedPage,
    WebsiteRenderedContentError,
    WebsiteRendererUnavailableError,
    _semaphores,
)
from framework.knowledge.sources.url_safety import URL_MAX_RESPONSE_BYTES

pytestmark = pytest.mark.unit


def _renderer(handler, **overrides) -> BrowserlessRenderer:  # noqa: ANN001
    options = {
        "enabled": True,
        "base_url": "https://production-sfo.browserless.io",
        "token": "super-secret-token",
        "timeout_seconds": 5,
        "max_concurrent_renders": 2,
        "max_retries": 1,
        "client": httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    }
    options.update(overrides)
    return BrowserlessRenderer(**options)


def _response(request: httpx.Request, *, content: bytes = b"<html><body><p>Rendered content</p></body></html>"):
    return httpx.Response(
        200,
        request=request,
        headers={
            "content-type": "text/html; charset=utf-8",
            "x-response-url": "https://example.test/final",
            "x-response-ip": "93.184.216.34",
            "x-response-code": "200",
        },
        content=content,
    )


def test_renderer_requires_fixed_https_origin_and_bounds_runtime_settings() -> None:
    with pytest.raises(ValueError, match="HTTPS origin"):
        _renderer(lambda request: _response(request), base_url="http://browserless.test/content?token=bad")

    renderer = _renderer(
        lambda request: _response(request),
        timeout_seconds=999,
        max_concurrent_renders=999,
        max_retries=999,
    )

    assert renderer.timeout_seconds == 60
    assert renderer.max_retries == 2


@pytest.fixture(autouse=True)
def _clear_semaphores():
    _semaphores.clear()
    yield
    _semaphores.clear()


@pytest.fixture
def allow_public_urls(monkeypatch):
    async def _allow(url: str) -> str:
        return url

    monkeypatch.setattr("framework.knowledge.sources.browserless.assert_url_fetch_allowed", _allow)


@pytest.mark.asyncio
async def test_render_returns_validated_html_and_safe_metadata(allow_public_urls) -> None:
    requests: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return _response(request)

    renderer = _renderer(_handler)
    result = await renderer.render(
        "https://example.test",
        allowed_hosts={"example.test"},
        allowed_netlocs={"example.test"},
    )

    assert result.html.startswith("<html>")
    assert result.final_url == "https://example.test/final"
    assert result.target_status == 200
    assert "token" not in requests[0].url.params
    assert requests[0].headers["authorization"] == "Bearer super-secret-token"
    assert requests[0].url.path == "/content"


@pytest.mark.asyncio
async def test_render_requires_enabled_configuration() -> None:
    called = False

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return _response(request)

    renderer = _renderer(_handler, enabled=False)

    with pytest.raises(WebsiteRendererUnavailableError, match="not configured"):
        await renderer.render(
            "https://example.test",
            allowed_hosts={"example.test"},
            allowed_netlocs={"example.test"},
        )
    assert called is False


@pytest.mark.asyncio
async def test_render_retries_transient_provider_status_then_succeeds(allow_public_urls) -> None:
    attempts = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503, request=request)
        return _response(request)

    result = await _renderer(_handler).render(
        "https://example.test",
        allowed_hosts={"example.test"},
        allowed_netlocs={"example.test"},
    )

    assert result.target_status == 200
    assert attempts == 2


@pytest.mark.asyncio
async def test_render_exhausts_timeout_retries_with_safe_error(allow_public_urls) -> None:
    attempts = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ReadTimeout("provider URL contains super-secret-token", request=request)

    with pytest.raises(WebsiteRendererUnavailableError, match="temporarily unavailable") as exc_info:
        await _renderer(_handler).render(
            "https://example.test",
            allowed_hosts={"example.test"},
            allowed_netlocs={"example.test"},
        )

    assert attempts == 2
    assert "super-secret-token" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_render_does_not_retry_provider_auth_rejection(allow_public_urls) -> None:
    attempts = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(401, request=request, content=b"token rejected")

    with pytest.raises(WebsiteRenderedContentError, match="rejected the request") as exc_info:
        await _renderer(_handler).render(
            "https://example.test",
            allowed_hosts={"example.test"},
            allowed_netlocs={"example.test"},
        )

    assert attempts == 1
    assert "token rejected" not in str(exc_info.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "match"),
    [
        ({"content-type": "application/json"}, "unsupported content type"),
        ({"content-type": "text/html"}, "omitted required target information"),
        (
            {
                "content-type": "text/html",
                "x-response-url": "https://example.test",
                "x-response-ip": "127.0.0.1",
                "x-response-code": "200",
            },
            "non-public address",
        ),
        (
            {
                "content-type": "text/html",
                "x-response-url": "https://example.test",
                "x-response-ip": "93.184.216.34",
                "x-response-code": "403",
            },
            "non-success status",
        ),
        (
            {
                "content-type": "text/html",
                "x-response-url": "https://outside.test",
                "x-response-ip": "93.184.216.34",
                "x-response-code": "200",
            },
            "outside the allowed host",
        ),
        (
            {
                "content-type": "text/html",
                "x-response-url": "https://example.test",
                "x-response-ip": "93.184.216.34",
                "x-response-code": "not-a-status",
            },
            "invalid target information",
        ),
    ],
)
async def test_render_rejects_invalid_provider_response(allow_public_urls, headers, match) -> None:  # noqa: ANN001
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request, headers=headers, content=b"not-secret-body")

    with pytest.raises(WebsiteRenderedContentError, match=match) as exc_info:
        await _renderer(_handler).render(
            "https://example.test",
            allowed_hosts={"example.test"},
            allowed_netlocs={"example.test"},
        )

    assert "super-secret-token" not in str(exc_info.value)
    assert "not-secret-body" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_render_rejects_oversized_response_without_leaking_body(allow_public_urls) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        return _response(request, content=b"x" * (URL_MAX_RESPONSE_BYTES + 1))

    with pytest.raises(WebsiteRenderedContentError, match="too large") as exc_info:
        await _renderer(_handler).render(
            "https://example.test",
            allowed_hosts={"example.test"},
            allowed_netlocs={"example.test"},
        )

    assert "super-secret-token" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_render_respects_process_concurrency_limit(allow_public_urls, monkeypatch) -> None:
    renderer = _renderer(lambda request: _response(request), max_concurrent_renders=1)
    active = 0
    maximum_active = 0

    async def _render_once(*_args, **_kwargs):
        nonlocal active, maximum_active
        active += 1
        maximum_active = max(maximum_active, active)
        await asyncio.sleep(0)
        active -= 1
        return RenderedPage("<html></html>", "https://example.test", "93.184.216.34", 200, 0.01)

    monkeypatch.setattr(renderer, "_render_with_retries", _render_once)
    await asyncio.gather(
        *(
            renderer.render(
                "https://example.test",
                allowed_hosts={"example.test"},
                allowed_netlocs={"example.test"},
            )
            for _ in range(3)
        )
    )

    assert maximum_active == 1


@pytest.mark.asyncio
async def test_render_fails_safely_when_concurrency_queue_times_out(allow_public_urls, monkeypatch) -> None:
    renderer = _renderer(lambda request: _response(request), max_concurrent_renders=1)
    counters: list[tuple[str, list[str] | None]] = []

    async def _time_out(_awaitable, *, timeout):  # noqa: ANN001
        assert timeout == renderer.timeout_seconds
        _awaitable.close()
        raise TimeoutError

    monkeypatch.setattr("framework.knowledge.sources.browserless.asyncio.wait_for", _time_out)
    monkeypatch.setattr(
        "framework.knowledge.sources.browserless.safe_increment",
        lambda metric, tags=None: counters.append((metric, tags)),
    )

    with pytest.raises(WebsiteRendererUnavailableError, match="temporarily unavailable"):
        await renderer.render(
            "https://example.test",
            allowed_hosts={"example.test"},
            allowed_netlocs={"example.test"},
        )

    assert counters == [("knowledge.website.render", ["outcome:concurrency_timeout"])]


@pytest.mark.asyncio
async def test_render_emits_bounded_success_metrics(allow_public_urls, monkeypatch) -> None:
    counters: list[tuple[str, list[str] | None]] = []
    histograms: list[tuple[str, float, list[str] | None]] = []

    monkeypatch.setattr(
        "framework.knowledge.sources.browserless.safe_increment",
        lambda metric, tags=None: counters.append((metric, tags)),
    )
    monkeypatch.setattr(
        "framework.knowledge.sources.browserless.safe_histogram",
        lambda metric, value, tags=None: histograms.append((metric, value, tags)),
    )

    await _renderer(lambda request: _response(request)).render(
        "https://example.test/private-path?secret=value",
        allowed_hosts={"example.test"},
        allowed_netlocs={"example.test"},
    )

    assert counters == [("knowledge.website.render", ["outcome:success"])]
    assert histograms[0][0] == "knowledge.website.render.duration_seconds"
    assert all("private-path" not in repr(metric) for metric in [counters, histograms])
    assert all("super-secret-token" not in repr(metric) for metric in [counters, histograms])
