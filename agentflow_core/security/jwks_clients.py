"""The process's signing-key cache per issuer or JWKS URL, used by the auth middleware to verify bearer tokens."""

from __future__ import annotations

from agentflow_core.security.jwks import AsyncJwksCache


class JwksClients:
    """One ``AsyncJwksCache`` per issuer or ``jwks:<url>``, so key sets are fetched and cached once.

    Cache contract: bounded by the trust configuration; entries live for the process. Lookups and inserts happen on
    the event loop with no await between them, so no lock is needed; tests reset it by replacing ``by_key``.
    """

    __slots__ = ("by_key",)

    def __init__(self) -> None:
        self.by_key: dict[str, AsyncJwksCache] = {}


jwks_clients = JwksClients()
