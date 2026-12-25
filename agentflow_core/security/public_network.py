"""One socket-boundary address policy for the two supported HTTP transport generations."""

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from typing import TypeVar

from agentflow_core.security.url_safety import UnsafeUrlError, UrlHostResolutionTimeoutError, resolve_public_addresses

SocketOption = tuple[int, int, int] | tuple[int, int, bytes | bytearray] | tuple[int, int, None, int]
_Stream = TypeVar("_Stream")


async def connect_public_tcp(
    connect: Callable[..., Awaitable[_Stream]],
    *,
    connect_error: type[Exception],
    timeout_error: type[Exception],
    host: str,
    port: int,
    timeout: float | None,  # noqa: ASYNC109  # ASYNC-1[owned-deadline]: the function enforces this deadline itself
    local_address: str | None,
    socket_options: Iterable[SocketOption] | None,
) -> _Stream:
    """Validate DNS at every new socket, then connect only to the vetted numeric address."""
    try:
        async with asyncio.timeout(timeout):
            addresses = await resolve_public_addresses(host, port)
            for index, address in enumerate(addresses):
                try:
                    return await connect(
                        address, port, timeout=timeout, local_address=local_address, socket_options=socket_options
                    )
                except connect_error:
                    if index == len(addresses) - 1:
                        raise
    except (TimeoutError, UrlHostResolutionTimeoutError) as exc:
        raise timeout_error("Public-network connection timed out") from exc
    except UnsafeUrlError as exc:
        raise connect_error(str(exc)) from exc
    raise AssertionError("Public address resolution returned no addresses")
