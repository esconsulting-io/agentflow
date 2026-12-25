from __future__ import annotations

import asyncio
from collections.abc import Container, Mapping
from dataclasses import dataclass
import ipaddress
import re
import socket
from urllib.parse import ParseResult, urljoin, urlparse

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult
from aiohttp.resolver import DefaultResolver

from agentflow_core.security.public_fetch_policy import public_fetch_headers


class UnsafeUrlError(ValueError):
    """Raised when a URL points at a disallowed network target."""


class UrlHostResolutionError(UnsafeUrlError):
    """Raised when a URL host does not resolve, so its network target cannot be vetted."""


class UrlHostResolutionTimeoutError(UrlHostResolutionError):
    """Raised when resolving a URL host takes longer than the vetting deadline."""


class UrlResponseTooLargeError(UnsafeUrlError):
    """Raised when a fetched body exceeds the configured byte limit."""


_LOCAL_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
}
URL_DNS_RESOLUTION_TIMEOUT_SECONDS = 5.0
URL_MAX_REDIRECTS = 3
URL_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_REDIRECT_STATUS_CODES = {301, 302, 303, 307, 308}

# Recognises an RFC-3986 scheme prefix while distinguishing it from a bare
# ``host:port`` input that the user expects auto-https'd.
#
# Two deliberate departures from the RFC's ``ALPHA *( ALPHA / DIGIT / "+" /
# "-" / "." )`` grammar:
#
#   1. Dot is dropped from the scheme char class. RFC allows it, but no
#      registered IANA scheme uses one, and including it makes
#      ``example.com:8080`` false-match as a scheme prefix and skip the
#      ``https://`` prepend.
#
#   2. The colon must NOT be followed by an all-digit port-shape
#      (``\d+`` then end-of-string or ``/?#``). The lookahead disqualifies
#      ``localhost:3000`` (which would otherwise look like
#      ``scheme=localhost, path=3000`` and pass through unchanged) and
#      lets ``host:port`` fall through to the ``https://`` branch while
#      keeping ``ftp:foo``, ``mailto:x@y``, ``tel:+1…`` schemed.
_SCHEME_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+\-]*:(?!\d+(?:$|[/?#]))")


def normalize_user_url(value: str | None) -> str | None:
    """Auto-prepend ``https://`` for schemeless input like ``example.com``.

    Pydantic's ``HttpUrl`` and our ``parse_http_url`` reject schemeless
    strings with confusing errors; users routinely paste bare hostnames
    into brand-asset and auto-fill forms. Normalize here so downstream
    SSRF/scheme validation sees a well-formed URL it can accept or reject
    cleanly.

    - ``None`` / blank → ``None`` (callers treat as "unset").
    - Any RFC-3986 scheme prefix (``http:``, ``https:``, ``ftp:``, …) is
      preserved as-is. Non-http(s) schemes are rejected by
      ``parse_http_url`` rather than silently double-schemed.
    - Protocol-relative ``//host/path`` is preserved as-is for the same
      reason.
    - Everything else is treated as a bare host/path and prefixed with
      ``https://``.
    """
    if value is None:
        return None
    trimmed = value.strip()
    if not trimmed:
        return None
    if trimmed.startswith("//"):
        return trimmed
    if _SCHEME_PREFIX_RE.match(trimmed):
        return trimmed
    return f"https://{trimmed}"


@dataclass(frozen=True)
class SafeUrlFetchResult:
    url: str
    status: int
    headers: Mapping[str, str]
    text: str
    body: bytes


def parse_http_url(raw_url: str) -> ParseResult:
    """Parse and validate the shape of a user-supplied fetch URL."""
    url = raw_url.strip()
    if not url:
        raise UnsafeUrlError("URL is required")

    try:
        parsed = urlparse(url)
    except ValueError as exc:
        raise UnsafeUrlError("URL is malformed") from exc
    if parsed.scheme.lower() not in {"http", "https"}:
        raise UnsafeUrlError("URL must use http:// or https://")
    if not parsed.hostname:
        raise UnsafeUrlError("URL must include a host")
    if parsed.username or parsed.password:
        raise UnsafeUrlError("URL credentials are not allowed")

    try:
        # Force urlparse to validate malformed port values.
        _ = parsed.port
    except ValueError as exc:
        raise UnsafeUrlError("URL contains an invalid port") from exc

    host = parsed.hostname or ""
    if _is_disallowed_hostname(host):
        raise UnsafeUrlError("URL host is not allowed")

    return parsed


def is_public_ip(address: str) -> bool:
    """Return True if `address` is a routable, non-special IPv4/IPv6 address."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip.is_global and not (
        ip.is_link_local or ip.is_loopback or ip.is_multicast or ip.is_private or ip.is_reserved or ip.is_unspecified
    )


def _is_disallowed_hostname(host: str) -> bool:
    normalized = host.rstrip(".").lower()
    return normalized in _LOCAL_HOSTNAMES or normalized.endswith(".localhost")


def _normalized_hostname(host: str) -> str:
    return host.rstrip(".").lower()


def _safe_redirect_target(
    current_url: str,
    location: str | None,
    *,
    allowed_hosts: Container[str] | None = None,
    allowed_netlocs: Container[str] | None = None,
) -> str:
    if not location:
        raise UnsafeUrlError("URL redirect is missing a location")

    redirected_url = urljoin(current_url, location.strip())
    parsed = parse_http_url(redirected_url)
    _enforce_allowed_scope(parsed, allowed_hosts=allowed_hosts, allowed_netlocs=allowed_netlocs, label="redirect")

    return parsed.geturl()


def _enforce_allowed_scope(
    parsed: ParseResult,
    *,
    allowed_hosts: Container[str] | None,
    allowed_netlocs: Container[str] | None,
    label: str,
) -> None:
    if allowed_hosts is not None and _normalized_hostname(parsed.hostname or "") not in allowed_hosts:
        raise UnsafeUrlError(f"URL {label} leaves the allowed host")
    if allowed_netlocs is not None and parsed.netloc.lower() not in allowed_netlocs:
        raise UnsafeUrlError(f"URL {label} leaves the allowed host")


async def assert_url_fetch_allowed(raw_url: str) -> str:
    """Reject URLs that could fetch local, private, reserved, or link-local network targets."""
    parsed = parse_http_url(raw_url)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    await resolve_public_addresses(host, port)
    return parsed.geturl()


async def resolve_public_addresses(host: str, port: int) -> tuple[str, ...]:
    """Resolve a public host to vetted numeric addresses for a direct connection."""
    if _is_disallowed_hostname(host):
        raise UnsafeUrlError("URL host is not allowed")

    if is_public_ip(host):
        return (host,)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise UnsafeUrlError("URL host resolves to a non-public address")

    try:
        addrinfos = await asyncio.wait_for(
            asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM),
            timeout=URL_DNS_RESOLUTION_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError as exc:
        raise UrlHostResolutionTimeoutError("URL host resolution timed out") from exc
    except socket.gaierror as exc:
        raise UrlHostResolutionError("URL host could not be resolved") from exc

    addresses = tuple(dict.fromkeys(str(info[4][0]) for info in addrinfos if info and info[4]))
    if not addresses:
        raise UrlHostResolutionError("URL host could not be resolved")
    if any(not is_public_ip(address) for address in addresses):
        raise UnsafeUrlError("URL host resolves to a non-public address")

    return addresses


async def fetch_text_with_safe_redirects(
    session: aiohttp.ClientSession,
    raw_url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float | int | None = None,  # noqa: ASYNC109  # ASYNC-1[transport-timeout]: the function enforces this deadline itself
    allowed_hosts: Container[str] | None = None,
    allowed_netlocs: Container[str] | None = None,
    max_redirects: int = URL_MAX_REDIRECTS,
    max_response_bytes: int = URL_MAX_RESPONSE_BYTES,
) -> SafeUrlFetchResult:
    """Fetch a 200 response's body and decoded text while validating each redirect target before following it."""
    current_url = raw_url
    for redirect_count in range(max_redirects + 1):
        safe_url = await assert_url_fetch_allowed(current_url)
        _enforce_allowed_scope(
            parse_http_url(safe_url),
            allowed_hosts=allowed_hosts,
            allowed_netlocs=allowed_netlocs,
            label="fetch",
        )
        request_timeout = aiohttp.ClientTimeout(total=float(timeout)) if timeout is not None else None
        hop_headers = await public_fetch_headers(safe_url, headers)
        response = await session.get(safe_url, headers=hop_headers, timeout=request_timeout, allow_redirects=False)
        try:
            response_headers = {str(key).lower(): value for key, value in response.headers.items()}
            if response.status not in _REDIRECT_STATUS_CODES:
                body = await _bounded_response_body(response, max_response_bytes) if response.status == 200 else b""
                text = body.decode(response.charset or "utf-8", errors="replace") if response.status == 200 else ""
                return SafeUrlFetchResult(
                    url=safe_url,
                    status=response.status,
                    headers=response_headers,
                    text=text,
                    body=body,
                )

            if redirect_count >= max_redirects:
                raise UnsafeUrlError("URL exceeded redirect limit")

            current_url = _safe_redirect_target(
                safe_url,
                response.headers.get("Location"),
                allowed_hosts=allowed_hosts,
                allowed_netlocs=allowed_netlocs,
            )
        finally:
            response.release()

    raise UnsafeUrlError("URL exceeded redirect limit")


async def _bounded_response_body(response: aiohttp.ClientResponse, max_response_bytes: int) -> bytes:
    content_length = response.headers.get("Content-Length")
    if content_length:
        try:
            declared_length = int(content_length)
        except ValueError:
            declared_length = 0
        if declared_length > max_response_bytes:
            raise UrlResponseTooLargeError("URL response is too large")

    body = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        body.extend(chunk)
        if len(body) > max_response_bytes:
            raise UrlResponseTooLargeError("URL response is too large")
    return bytes(body)


class PublicNetworkResolver(AbstractResolver):
    """aiohttp resolver that refuses local, private, reserved, and link-local addresses."""

    def __init__(self) -> None:
        self._resolver = DefaultResolver()

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: socket.AddressFamily = socket.AF_INET,
    ) -> list[ResolveResult]:
        if _is_disallowed_hostname(host):
            raise UnsafeUrlError("URL host is not allowed")

        records = await self._resolver.resolve(host, port, family)
        if not records:
            raise UrlHostResolutionError("URL host could not be resolved")

        addresses = {str(record["host"]) for record in records}
        if any(not is_public_ip(address) for address in addresses):
            raise UnsafeUrlError("URL host resolves to a non-public address")

        return records

    async def close(self) -> None:
        await self._resolver.close()
