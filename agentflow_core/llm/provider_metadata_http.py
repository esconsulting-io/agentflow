"""Process-owned transport for model inventory, with request-owned credentials."""

from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx

from agentflow_core.utils.client_registry import ClientRegistry
from agentflow_core.utils.http_client import create_http_client


def _new_client(_origin: bytes) -> httpx.AsyncClient:
    return create_http_client(
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        follow_redirects=False,
        cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
    )


# One client per provider origin: a hung provider must not hold the connections
# another provider's probe needs.
_clients: ClientRegistry[bytes, httpx.AsyncClient] = ClientRegistry(_new_client, is_closed=lambda c: c.is_closed)


def get_provider_metadata_client(url: str) -> httpx.AsyncClient:
    return _clients.get(httpx.URL(url).netloc)


async def close_provider_metadata_client() -> None:
    for client in _clients.drain():
        await client.aclose()
