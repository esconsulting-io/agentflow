"""Caller-owned HTTP clients with bounded pools and I/O."""

from typing import Any

import aiohttp
import httpx
import httpx2


def create_http_client(**kwargs: Any) -> httpx.AsyncClient:
    """Create a caller-owned HTTP pool; callers close it at the end of their job or service lifetime.

    Explicit transport, authentication, redirect and timeout policies belong to the caller.
    Unspecified timeouts and connection limits are bounded here.
    """
    kwargs.setdefault("timeout", httpx.Timeout(30.0, connect=10.0))
    kwargs.setdefault(
        "limits",
        httpx.Limits(
            max_keepalive_connections=50,
            max_connections=100,
            keepalive_expiry=90.0,
        ),
    )
    return httpx.AsyncClient(**kwargs)


def create_http2_client(**kwargs: Any) -> httpx2.AsyncClient:
    """Create a caller-owned client for the MCP SDK's httpx2 transport protocol."""
    kwargs.setdefault("timeout", httpx2.Timeout(30.0, connect=10.0))
    kwargs.setdefault("limits", httpx2.Limits(max_keepalive_connections=50, max_connections=100, keepalive_expiry=90.0))
    return httpx2.AsyncClient(**kwargs)


def create_http_session(**kwargs: Any) -> aiohttp.ClientSession:
    """Create a caller-owned aiohttp session with bounded I/O and the caller's network policy."""
    kwargs.setdefault("timeout", aiohttp.ClientTimeout(total=30, connect=10.0))
    if "connector" not in kwargs:
        kwargs["connector"] = aiohttp.TCPConnector(limit=100)
    return aiohttp.ClientSession(**kwargs)
