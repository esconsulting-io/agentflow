"""HTTPX2 public-network transport, isolated from existing HTTPX1 provider clients."""

from collections.abc import Iterable
from typing import cast

import httpcore2
import httpx2

from agentflow_core.security.public_network import SocketOption, connect_public_tcp


class _PublicNetworkBackend(httpcore2.AsyncNetworkBackend):
    def __init__(self) -> None:
        self._backend = cast(httpcore2.AsyncNetworkBackend, httpcore2.AnyIOBackend())

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109  # ASYNC-1[transport-timeout]: httpcore backend protocol signature
        local_address: str | None = None,
        socket_options: Iterable[SocketOption] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        return await connect_public_tcp(
            self._backend.connect_tcp,
            connect_error=httpcore2.ConnectError,
            timeout_error=httpcore2.ConnectTimeout,
            host=host,
            port=port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )


def public_http2_transport() -> httpx2.AsyncHTTPTransport:
    """Preserve origin Host, TLS SNI and verification while vetting each newly opened socket."""
    transport = httpx2.AsyncHTTPTransport(verify=httpx2.create_ssl_context(trust_env=True), trust_env=False)
    transport._pool._network_backend = _PublicNetworkBackend()
    return transport
