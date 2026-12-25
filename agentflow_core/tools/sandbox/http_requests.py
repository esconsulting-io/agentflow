"""Bounded, public-network HTTP transport owned by the host, never by sandbox code."""

from __future__ import annotations

import base64
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from agentflow_core.evals.context import guard_business_egress
from agentflow_core.security.url_safety import PublicNetworkResolver, assert_url_fetch_allowed
from agentflow_core.utils.http_client import create_http_session

MAX_SANDBOX_HTTP_BYTES = 1024 * 1024


async def sandbox_http_request(
    url: str, *, method: str, headers: dict[str, str], body: bytes | None, allowed_hosts: tuple[str, ...]
) -> dict[str, Any]:
    """Fetch one approved public origin, with redirects refused and a hard response cap."""
    target = urlsplit(url)
    if (
        target.scheme not in {"http", "https"}
        or target.username
        or target.password
        or target.hostname not in allowed_hosts
    ):
        raise ValueError("Sandbox HTTP requires an allowlisted HTTP(S) destination")
    if method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}:
        raise ValueError("Unsupported sandbox HTTP method")
    if body is not None and len(body) > MAX_SANDBOX_HTTP_BYTES:
        raise ValueError("Sandbox HTTP request exceeds the 1 MiB limit")
    await assert_url_fetch_allowed(url)
    guard_business_egress(boundary="sandbox", operation="http_request")
    try:
        async with (
            create_http_session(
                connector=aiohttp.TCPConnector(resolver=PublicNetworkResolver()),
                timeout=aiohttp.ClientTimeout(total=20),
                trust_env=False,
            ) as session,
            session.request(method, url, headers=headers, data=body, allow_redirects=False) as response,
        ):
            if 300 <= response.status < 400:
                raise ValueError("Sandbox HTTP redirects are not permitted")
            content = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                content.extend(chunk)
                if len(content) > MAX_SANDBOX_HTTP_BYTES:
                    raise ValueError("Sandbox HTTP response exceeds the 1 MiB limit")
            return {
                "status": response.status,
                "headers": {key: value for key, value in response.headers.items() if key.lower() != "set-cookie"},
                "body_base64": base64.b64encode(content).decode("ascii"),
            }
    except (aiohttp.ClientError, TimeoutError):
        # Transport exceptions can contain credential-bearing query strings.
        raise ValueError("Sandbox HTTP request failed") from None
