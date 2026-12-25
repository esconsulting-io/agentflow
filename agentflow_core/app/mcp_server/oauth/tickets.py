"""Signed, short-lived tickets that carry OAuth transaction state without server storage.

Each ticket kind has its own derived key, ``typ`` header and audience, so no ticket verifies as another kind or as
an access token. Transaction tickets also carry the SHA-256 of a browser-binding cookie: a ticket is only honoured in
the browser that started the flow, which defeats login CSRF and consent CSRF.
"""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import hmac
import secrets
import time
from typing import Final, Literal

import jwt

from agentflow_core.agent_mcp.tokens import TOKEN_ALGORITHM, agent_mcp_issuer, derive_agent_mcp_key
from agentflow_core.utils.json_types import JsonObject

TicketKind = Literal["authorize", "consent", "client"]

BINDING_COOKIE_NAME: Final = "agentflow_mcp_oauth"
BINDING_COOKIE_PATH: Final = "/oauth"
_BINDING_VALUE_LENGTH: Final = 43
TRANSACTION_TTL_SECONDS: Final = 600


class TicketError(Exception):
    """A ticket is malformed, forged, expired, or of the wrong kind."""


def _typ(kind: TicketKind) -> str:
    return f"agentflow-mcp-{kind}+jwt"


def _audience(kind: TicketKind) -> str:
    return f"{agent_mcp_issuer()}/oauth/{kind}"


def sign_ticket(kind: TicketKind, payload: Mapping[str, object], *, ttl_seconds: int | None) -> str:
    claims = dict(payload)
    now = int(time.time())
    claims.update({"iss": agent_mcp_issuer(), "aud": _audience(kind), "iat": now})
    if ttl_seconds is not None:
        claims["exp"] = now + ttl_seconds
    return jwt.encode(
        claims, derive_agent_mcp_key(f"ticket:{kind}"), algorithm=TOKEN_ALGORITHM, headers={"typ": _typ(kind)}
    )


def verify_ticket(kind: TicketKind, token: str, *, expiring: bool) -> JsonObject:
    try:
        header = jwt.get_unverified_header(token)
        if header.get("typ") != _typ(kind):
            raise TicketError(f"wrong ticket type for {kind}")
        return jwt.decode(
            token,
            derive_agent_mcp_key(f"ticket:{kind}"),
            algorithms=[TOKEN_ALGORITHM],
            audience=_audience(kind),
            issuer=agent_mcp_issuer(),
            options={"require": ["iss", "aud", "iat", *(["exp"] if expiring else [])]},
        )
    except jwt.InvalidTokenError as exc:
        raise TicketError(f"invalid {kind} ticket: {type(exc).__name__}") from exc


def new_binding_value() -> str:
    return secrets.token_urlsafe(32)


def is_well_formed_binding(value: str | None) -> bool:
    return isinstance(value, str) and len(value) == _BINDING_VALUE_LENGTH and value.isascii()


def binding_hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def binding_matches(ticket: Mapping[str, object], cookie_value: str | None) -> bool:
    expected = ticket.get("binding")
    if not isinstance(expected, str) or not is_well_formed_binding(cookie_value):
        return False
    if cookie_value is None:
        raise RuntimeError("binding cookie was validated as well formed")
    return hmac.compare_digest(expected, binding_hash(cookie_value))
