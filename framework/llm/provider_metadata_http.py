"""Process-owned transport for model inventory, with request-owned credentials."""

from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx

# One client per provider origin: a hung provider must not hold the connections
# another provider's probe needs.
_clients: dict[bytes, httpx.AsyncClient] = {}


def get_provider_metadata_client(url: str) -> httpx.AsyncClient:
    origin = httpx.URL(url).netloc
    client = _clients.get(origin)
    if client is None or client.is_closed:
        client = _clients[origin] = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            follow_redirects=False,
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
        )
    return client


async def close_provider_metadata_client() -> None:
    clients = list(_clients.values())
    _clients.clear()
    for client in clients:
        await client.aclose()
