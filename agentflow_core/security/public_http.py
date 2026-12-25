"""Public-network HTTP connections with DNS validation at the socket boundary."""

from collections.abc import Iterable
from typing import cast

import httpcore
import httpx

from agentflow_core.security.public_network import SocketOption, connect_public_tcp


class _PublicNetworkBackend(httpcore.AsyncNetworkBackend):
    def __init__(self) -> None:
        self._backend = cast(httpcore.AsyncNetworkBackend, httpcore.AnyIOBackend())

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109  # ASYNC-1[transport-timeout]: httpcore backend protocol signature
        local_address: str | None = None,
        socket_options: Iterable[SocketOption] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        return await connect_public_tcp(
            self._backend.connect_tcp,
            connect_error=httpcore.ConnectError,
            timeout_error=httpcore.ConnectTimeout,
            host=host,
            port=port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )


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
