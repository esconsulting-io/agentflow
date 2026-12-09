"""The process's PyJWKClient per issuer or JWKS URL, used by the auth middleware to verify bearer tokens."""

from __future__ import annotations

import threading

import jwt


class JwksClients:
    """One PyJWKClient per issuer or JWKS URL, so key sets are fetched and cached once; writes hold ``lock``."""

    __slots__ = ("by_key", "lock")

    def __init__(self) -> None:
        self.by_key: dict[str, jwt.PyJWKClient] = {}
        self.lock = threading.Lock()


jwks_clients = JwksClients()
