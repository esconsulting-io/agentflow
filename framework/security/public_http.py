"""Public-network HTTP connections with DNS validation at the socket boundary."""

import asyncio
from collections.abc import Iterable
from typing import cast

import httpcore
import httpx

from framework.knowledge.sources.url_safety import (
    UnsafeUrlError,
    UrlHostResolutionTimeoutError,
    resolve_public_addresses,
)

SocketOption = tuple[int, int, int] | tuple[int, int, bytes | bytearray] | tuple[int, int, None, int]


class _PublicNetworkBackend(httpcore.AsyncNetworkBackend):
    def __init__(self) -> None:
        self._backend = cast(httpcore.AsyncNetworkBackend, httpcore.AnyIOBackend())

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[SocketOption] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        try:
            async with asyncio.timeout(timeout):
                addresses = await resolve_public_addresses(host, port)
                for index, address in enumerate(addresses):
                    try:
                        return await self._backend.connect_tcp(
                            address,
                            port,
                            timeout=timeout,
                            local_address=local_address,
                            socket_options=socket_options,
                        )
                    except httpcore.ConnectError:
                        if index == len(addresses) - 1:
                            raise
        except (TimeoutError, UrlHostResolutionTimeoutError) as exc:
            raise httpcore.ConnectTimeout("Public-network connection timed out") from exc
        except UnsafeUrlError as exc:
            raise httpcore.ConnectError(str(exc)) from exc
        raise AssertionError("Public address resolution returned no addresses")


def public_http_transport() -> httpx.AsyncHTTPTransport:
    """Keep HTTPX's streaming/error adapter and HTTP origin pools; vet each new socket.

    HTTPX does not expose HTTPCore's network_backend constructor argument. This
    isolated adapter sets it before the pool opens any connections. URLs, Host,
    TLS SNI and certificate verification remain owned by the normal transport.
    """
    # Resolve installation CA roots explicitly while keeping environment proxies disabled at both layers.
    transport = httpx.AsyncHTTPTransport(verify=httpx.create_ssl_context(trust_env=True), trust_env=False)
    transport._pool._network_backend = _PublicNetworkBackend()
    return transport
