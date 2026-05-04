from __future__ import annotations

import asyncio
import socket

import pytest

from framework.knowledge.sources.url_safety import (
    PublicNetworkResolver,
    UnsafeUrlError,
    assert_url_fetch_allowed,
    fetch_text_with_safe_redirects,
    normalize_user_url,
    parse_http_url,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com/file",
        "http://localhost",
        "http://app.localhost",
        "http://user:pass@example.com",
        "http://example.com:bad",
        "http://[::1",
    ],
)
def test_parse_http_url_rejects_unsafe_shapes(url: str) -> None:
    with pytest.raises(UnsafeUrlError):
        parse_http_url(url)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Bare hosts get auto-https'd.
        ("syncly.us", "https://syncly.us"),
        ("  syncly.us  ", "https://syncly.us"),
        ("example.com/path?q=1", "https://example.com/path?q=1"),
        # Already-schemed inputs pass through unchanged.
        ("http://example.com", "http://example.com"),
        ("https://example.com", "https://example.com"),
        # Schemeless-colon inputs (e.g. ``ftp:foo``, ``mailto:x@y``) must NOT
        # be wrapped to ``https://ftp:foo`` — the previous ``"://" in s``
        # heuristic missed them. Pass through so parse_http_url rejects
        # cleanly with a "must use http(s)" error rather than an
        # "invalid port" error from the mangled prefix.
        ("ftp:foo", "ftp:foo"),
        ("mailto:user@example.com", "mailto:user@example.com"),
        ("ftp://example.com/file", "ftp://example.com/file"),
        ("tel:+15555550123", "tel:+15555550123"),
        # Bare ``host:port`` (and host:port/path) MUST NOT be misread as
        # scheme-prefixed — that's the regression from the first fix.
        # ``example.com:8080`` looks like a scheme to a permissive regex,
        # but it's a host:port and the user expects auto-https.
        ("example.com:8080", "https://example.com:8080"),
        ("mysite.co:3000", "https://mysite.co:3000"),
        ("example.com:8080/path", "https://example.com:8080/path"),
        ("localhost:3000", "https://localhost:3000"),
        ("localhost:3000/api?x=1", "https://localhost:3000/api?x=1"),
        # Protocol-relative passes through.
        ("//example.com/path", "//example.com/path"),
        # Blank → None (callers treat as unset).
        ("", None),
        ("   ", None),
        (None, None),
    ],
)
def test_normalize_user_url_handles_user_input(raw: str | None, expected: str | None) -> None:
    assert normalize_user_url(raw) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1",
        "http://10.0.0.1",
        "http://172.16.0.1",
        "http://192.168.1.1",
        "http://169.254.169.254",
        "http://224.0.0.1",
        "http://240.0.0.1",
        "http://[::1]",
        "http://[fc00::1]",
        "http://[ff02::1]",
    ],
)
async def test_assert_url_fetch_allowed_rejects_non_public_ip_literals(url: str) -> None:
    with pytest.raises(UnsafeUrlError, match="non-public"):
        await assert_url_fetch_allowed(url)


@pytest.mark.asyncio
async def test_assert_url_fetch_allowed_rejects_hostnames_that_resolve_to_private_addresses(monkeypatch) -> None:
    def _fake_getaddrinfo(*_args, **_kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 80))]

    monkeypatch.setattr("framework.knowledge.sources.url_safety.socket.getaddrinfo", _fake_getaddrinfo)

    with pytest.raises(UnsafeUrlError, match="non-public"):
        await assert_url_fetch_allowed("https://example.test")


@pytest.mark.asyncio
async def test_assert_url_fetch_allowed_accepts_public_resolutions(monkeypatch) -> None:
    def _fake_getaddrinfo(*_args, **_kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr("framework.knowledge.sources.url_safety.socket.getaddrinfo", _fake_getaddrinfo)

    assert await assert_url_fetch_allowed("https://example.test/path") == "https://example.test/path"


@pytest.mark.asyncio
async def test_assert_url_fetch_allowed_bounds_dns_resolution_time(monkeypatch) -> None:
    async def _slow_to_thread(*_args, **_kwargs):
        await asyncio.sleep(0.05)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr("framework.knowledge.sources.url_safety.asyncio.to_thread", _slow_to_thread)
    monkeypatch.setattr("framework.knowledge.sources.url_safety.URL_DNS_RESOLUTION_TIMEOUT_SECONDS", 0.001)

    with pytest.raises(UnsafeUrlError, match="timed out"):
        await assert_url_fetch_allowed("https://example.test/path")


@pytest.mark.asyncio
async def test_public_network_resolver_rejects_non_public_connection_targets() -> None:
    class _FakeResolver:
        async def resolve(self, *_args, **_kwargs):
            return [{"hostname": "example.test", "host": "127.0.0.1", "port": 80, "family": 2, "proto": 6, "flags": 0}]

        async def close(self) -> None:
            return None

    resolver = PublicNetworkResolver()
    resolver._resolver = _FakeResolver()

    with pytest.raises(UnsafeUrlError, match="non-public"):
        await resolver.resolve("example.test", 80)


class _FakeResponse:
    def __init__(self, status: int, headers: dict[str, str] | None = None, text: str = "") -> None:
        self.status = status
        self.headers = headers or {}
        self._text = text
        self.charset = "utf-8"
        self.content = _FakeContent(text)
        self.released = False

    async def text(self) -> str:
        return self._text

    def release(self) -> None:
        self.released = True


class _FakeContent:
    def __init__(self, text: str) -> None:
        self._text = text

    async def iter_chunked(self, _size: int):
        yield self._text.encode("utf-8")


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self._responses = responses
        self.requests: list[tuple[str, dict]] = []

    async def get(self, url: str, **kwargs) -> _FakeResponse:
        self.requests.append((url, kwargs))
        return self._responses.pop(0)


def _stub_public_dns(monkeypatch) -> None:
    def _fake_getaddrinfo(*_args, **_kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr("framework.knowledge.sources.url_safety.socket.getaddrinfo", _fake_getaddrinfo)


@pytest.mark.asyncio
async def test_fetch_text_with_safe_redirects_validates_each_location(monkeypatch) -> None:
    _stub_public_dns(monkeypatch)
    first = _FakeResponse(301, {"Location": "https://www.example.test/final"})
    second = _FakeResponse(200, {"Content-Type": "text/html"}, "<html>ok</html>")
    session = _FakeSession([first, second])

    result = await fetch_text_with_safe_redirects(
        session,
        "http://example.test/start",
        allowed_hosts={"example.test", "www.example.test"},
    )

    assert result.url == "https://www.example.test/final"
    assert result.text == "<html>ok</html>"
    assert result.headers.get("content-type") == "text/html"
    assert first.released is True
    assert second.released is True
    assert [url for url, _ in session.requests] == [
        "http://example.test/start",
        "https://www.example.test/final",
    ]
    assert all(request["allow_redirects"] is False for _, request in session.requests)


@pytest.mark.asyncio
async def test_fetch_text_with_safe_redirects_rejects_initial_cross_host(monkeypatch) -> None:
    _stub_public_dns(monkeypatch)
    session = _FakeSession([])

    with pytest.raises(UnsafeUrlError, match="allowed host"):
        await fetch_text_with_safe_redirects(
            session,
            "http://example.test/start",
            allowed_hosts={"www.example.test"},
        )

    assert session.requests == []


@pytest.mark.asyncio
async def test_fetch_text_with_safe_redirects_rejects_private_redirect_targets(monkeypatch) -> None:
    _stub_public_dns(monkeypatch)
    first = _FakeResponse(302, {"Location": "http://127.0.0.1/admin"})
    session = _FakeSession([first])

    with pytest.raises(UnsafeUrlError, match="non-public"):
        await fetch_text_with_safe_redirects(session, "http://example.test/start")

    assert first.released is True
    assert [url for url, _ in session.requests] == ["http://example.test/start"]


@pytest.mark.asyncio
async def test_fetch_text_with_safe_redirects_rejects_cross_host_redirects(monkeypatch) -> None:
    _stub_public_dns(monkeypatch)
    first = _FakeResponse(302, {"Location": "https://evil.test/final"})
    session = _FakeSession([first])

    with pytest.raises(UnsafeUrlError, match="allowed host"):
        await fetch_text_with_safe_redirects(
            session,
            "http://example.test/start",
            allowed_hosts={"example.test", "www.example.test"},
        )

    assert first.released is True
    assert [url for url, _ in session.requests] == ["http://example.test/start"]


@pytest.mark.asyncio
async def test_fetch_text_with_safe_redirects_rejects_cross_netloc_redirects(monkeypatch) -> None:
    _stub_public_dns(monkeypatch)
    first = _FakeResponse(302, {"Location": "https://example.test:9000/final"})
    session = _FakeSession([first])

    with pytest.raises(UnsafeUrlError, match="allowed host"):
        await fetch_text_with_safe_redirects(
            session,
            "https://example.test:8080/start",
            allowed_hosts={"example.test"},
            allowed_netlocs={"example.test:8080"},
        )

    assert first.released is True
    assert [url for url, _ in session.requests] == ["https://example.test:8080/start"]


@pytest.mark.asyncio
async def test_fetch_text_with_safe_redirects_bounds_response_body(monkeypatch) -> None:
    _stub_public_dns(monkeypatch)
    response = _FakeResponse(200, {"Content-Type": "text/plain"}, "abcdef")
    session = _FakeSession([response])

    with pytest.raises(UnsafeUrlError, match="too large"):
        await fetch_text_with_safe_redirects(session, "http://example.test/start", max_response_bytes=3)

    assert response.released is True
