from __future__ import annotations

import asyncio
import socket
from unittest.mock import AsyncMock

import pytest

from agentflow_core.extensions import register_public_fetch_policy
from agentflow_core.security.public_fetch_policy import restore_public_fetch_policies, snapshot_public_fetch_policies
from agentflow_core.security.url_safety import (
    PublicNetworkResolver,
    UnsafeUrlError,
    assert_url_fetch_allowed,
    fetch_text_with_safe_redirects,
    normalize_user_url,
    parse_http_url,
)


@pytest.mark.protected_behavior("security-0518")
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


@pytest.mark.protected_behavior("security-0517")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Bare hosts get auto-https'd.
        ("contoso.example.com", "https://contoso.example.com"),
        ("  contoso.example.com  ", "https://contoso.example.com"),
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


@pytest.mark.protected_behavior("security-0510")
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


@pytest.mark.protected_behavior("security-0509")
async def test_assert_url_fetch_allowed_rejects_hostnames_that_resolve_to_private_addresses(monkeypatch) -> None:
    def _fake_getaddrinfo(*_args, **_kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 80))]

    monkeypatch.setattr("agentflow_core.security.url_safety.socket.getaddrinfo", _fake_getaddrinfo)

    with pytest.raises(UnsafeUrlError, match="non-public"):
        await assert_url_fetch_allowed("https://example.test")


@pytest.mark.protected_behavior("security-0507")
async def test_assert_url_fetch_allowed_accepts_public_resolutions(monkeypatch) -> None:
    def _fake_getaddrinfo(*_args, **_kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr("agentflow_core.security.url_safety.socket.getaddrinfo", _fake_getaddrinfo)

    assert await assert_url_fetch_allowed("https://example.test/path") == "https://example.test/path"


@pytest.mark.protected_behavior("security-0508")
async def test_assert_url_fetch_allowed_bounds_dns_resolution_time(monkeypatch) -> None:
    async def _slow_to_thread(*_args, **_kwargs):
        await asyncio.sleep(0.05)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr("agentflow_core.security.url_safety.asyncio.to_thread", _slow_to_thread)
    monkeypatch.setattr("agentflow_core.security.url_safety.URL_DNS_RESOLUTION_TIMEOUT_SECONDS", 0.001)

    with pytest.raises(UnsafeUrlError, match="timed out"):
        await assert_url_fetch_allowed("https://example.test/path")


@pytest.mark.protected_behavior("security-0519")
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

    monkeypatch.setattr("agentflow_core.security.url_safety.socket.getaddrinfo", _fake_getaddrinfo)


@pytest.fixture
def no_public_fetch_policies():
    """Start from an empty public-fetch policy registry and put the process's policies back afterwards."""
    snapshot = snapshot_public_fetch_policies()
    restore_public_fetch_policies({})
    yield
    restore_public_fetch_policies(snapshot)


@pytest.mark.protected_behavior("security-0516")
async def test_fetch_text_with_safe_redirects_validates_each_location(monkeypatch, no_public_fetch_policies) -> None:
    _stub_public_dns(monkeypatch)
    access = AsyncMock()
    register_public_fetch_policy(
        "provider.example.test", user_agent="Example Research contact@example.test", before_request=access
    )
    for overlap in ("provider.example.test", "data.provider.example.test", "example.test"):
        with pytest.raises(ValueError):
            register_public_fetch_policy(overlap, user_agent="Other")
    first = _FakeResponse(301, {"Location": "https://provider.example.test.external.test/external"})
    second = _FakeResponse(302, {"Location": "https://data.provider.example.test/final"})
    third = _FakeResponse(200, {"Content-Type": "text/html"}, "<html>ok</html>")
    session = _FakeSession([first, second, third])
    headers = {"user-agent": "Generic reader", "Accept": "text/html"}

    result = await fetch_text_with_safe_redirects(
        session,
        "https://www.provider.example.test/start",
        headers=headers,
        allowed_hosts={
            "www.provider.example.test",
            "provider.example.test.external.test",
            "data.provider.example.test",
        },
    )

    assert result.url == "https://data.provider.example.test/final"
    assert result.text == "<html>ok</html>"
    assert result.headers.get("content-type") == "text/html"
    assert all(response.released for response in (first, second, third))
    assert [url for url, _ in session.requests] == [
        "https://www.provider.example.test/start",
        "https://provider.example.test.external.test/external",
        "https://data.provider.example.test/final",
    ]
    assert [request["headers"] for _, request in session.requests] == [
        {"User-Agent": "Example Research contact@example.test", "Accept": "text/html"},
        headers,
        {"User-Agent": "Example Research contact@example.test", "Accept": "text/html"},
    ]
    assert headers == {"user-agent": "Generic reader", "Accept": "text/html"}
    assert all(request["allow_redirects"] is False for _, request in session.requests)
    assert access.await_count == 2


@pytest.mark.protected_behavior("security-0514")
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


@pytest.mark.protected_behavior("security-0515")
async def test_fetch_text_with_safe_redirects_rejects_private_redirect_targets(monkeypatch) -> None:
    _stub_public_dns(monkeypatch)
    first = _FakeResponse(302, {"Location": "http://127.0.0.1/admin"})
    session = _FakeSession([first])

    with pytest.raises(UnsafeUrlError, match="non-public"):
        await fetch_text_with_safe_redirects(session, "http://example.test/start")

    assert first.released is True
    assert [url for url, _ in session.requests] == ["http://example.test/start"]


@pytest.mark.protected_behavior("security-0512")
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


@pytest.mark.protected_behavior("security-0513")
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


@pytest.mark.protected_behavior("security-0511")
async def test_fetch_text_with_safe_redirects_bounds_response_body(monkeypatch) -> None:
    _stub_public_dns(monkeypatch)
    response = _FakeResponse(200, {"Content-Type": "text/plain"}, "abcdef")
    session = _FakeSession([response])

    with pytest.raises(UnsafeUrlError, match="too large"):
        await fetch_text_with_safe_redirects(session, "http://example.test/start", max_response_bytes=3)

    assert response.released is True
