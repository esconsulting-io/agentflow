"""OpenID Connect discovery: an issuer's provider metadata, fetched once, checked and cached.

Used by bearer-token verification for a trusted issuer with ``discovery: true``; reusable by other OIDC clients.
``OidcDiscoveryCache`` fetches ``{issuer}/.well-known/openid-configuration`` through the owner's ``fetch`` (security is
a foundation unit and does not import the HTTP pool), requires the document's ``issuer`` to equal the configured issuer
exactly (OpenID Connect Discovery 1.0, section 4.3), and checks ``jwks_uri`` before anything fetches keys from it:
https on a public address, or any http(s) URL when the owner allows private networks (local development). The other
endpoints are returned unchecked; ``check_discovered_url`` applies the same rule before one is used.

A failure raises ``OidcDiscoveryError``. Callers fail the request (503); they never fall back to another verifier or to
the issuer's default JWKS path.

Cache contract: one entry per issuer string, per process; bounded by the trust configuration. Metadata is reused for
``ttl`` seconds. A refresh whose fetch fails (``OidcDiscoveryUnavailable``: transport, HTTP status or decoding) keeps
serving that issuer's last checked metadata, reports it through ``on_stale_metadata`` and retries after
``failure_cooldown`` seconds. A refreshed document that fails a check replaces the metadata: the issuer fails until a
document passes. An issuer that has never been discovered fails for the cooldown, so an unreachable issuer costs one
fetch per cooldown instead of one per request. Concurrent misses on one event loop share a single fetch. ``clear()``
is the test reset.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
import time
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit
import weakref

from agentflow_core.security.url_safety import assert_url_fetch_allowed

DiscoveryFetch = Callable[[str], Awaitable[dict[str, Any]]]
# Called with the issuer and the failure when a failed refresh keeps serving the issuer's last checked metadata.
StaleMetadataReporter = Callable[[str, str], None]

DEFAULT_DISCOVERY_TTL_SECONDS = 3600.0
DEFAULT_DISCOVERY_FAILURE_COOLDOWN_SECONDS = 30.0


class OidcDiscoveryError(Exception):
    """The issuer's discovery document could not be fetched or failed a check."""


class OidcDiscoveryUnavailable(OidcDiscoveryError):
    """The issuer's discovery document could not be fetched: a transport, HTTP status or decoding failure."""


@dataclass(frozen=True)
class OidcProviderMetadata:
    """An issuer's discovery document: checked ``issuer`` and ``jwks_uri``, and unchecked endpoints and document."""

    issuer: str
    jwks_uri: str
    authorization_endpoint: str | None
    token_endpoint: str | None
    document: Mapping[str, Any]


def discovery_url(issuer: str) -> str:
    """``{issuer}/.well-known/openid-configuration``, with the issuer's trailing ``/`` removed first."""
    return f"{issuer.rstrip('/')}/.well-known/openid-configuration"


async def check_discovered_url(url: str, *, field: str, allow_private_network: bool) -> None:
    """Refuse a discovery document's ``field`` URL that is not https on a public address; raises ``OidcDiscoveryError``.

    ``allow_private_network`` (local development) accepts any http(s) URL. The cache checks ``jwks_uri``, which every
    consumer needs. An owner that uses another endpoint checks it here before each use, so an endpoint nobody uses
    cannot fail token verification.
    """
    try:
        parsed = urlsplit(url)
        _ = parsed.port  # urlsplit checks the port only when it is read
    except ValueError as exc:
        raise OidcDiscoveryError(f"Discovery {field} is malformed") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise OidcDiscoveryError(f"Discovery {field} is not an absolute http(s) URL without credentials")
    if allow_private_network:
        return
    if parsed.scheme != "https":
        raise OidcDiscoveryError(f"Discovery {field} must use https")
    try:
        await assert_url_fetch_allowed(url)
    except ValueError as exc:  # UnsafeUrlError, or UnicodeError for a host the resolver cannot encode
        raise OidcDiscoveryError(f"Discovery {field} is not allowed: {exc}") from exc


def _optional_url(document: Mapping[str, Any], field: str) -> str | None:
    value = document.get(field)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise OidcDiscoveryError(f"Discovery {field} must be a non-empty string")
    return value


@dataclass(frozen=True)
class _Cached:
    metadata: OidcProviderMetadata | None
    failure: str | None
    expires_at: float


class OidcDiscoveryCache:
    """Provider metadata per issuer, fetched on the event loop and cached with a TTL and a failure cooldown."""

    def __init__(
        self,
        *,
        fetch: DiscoveryFetch,
        allow_private_network: Callable[[], bool],
        ttl: float = DEFAULT_DISCOVERY_TTL_SECONDS,
        failure_cooldown: float = DEFAULT_DISCOVERY_FAILURE_COOLDOWN_SECONDS,
        on_stale_metadata: StaleMetadataReporter | None = None,
    ) -> None:
        self._fetch = fetch
        self._on_stale_metadata = on_stale_metadata
        self._allow_private_network = allow_private_network
        self._ttl = ttl
        self._failure_cooldown = failure_cooldown
        self._cached: dict[str, _Cached] = {}
        # One fetch in flight per issuer and event loop: concurrent misses share it. Keyed by loop because a task
        # cannot be awaited from another loop (test clients run several).
        self._inflight: dict[str, weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Task[_Cached]]] = {}

    def clear(self) -> None:
        self._cached = {}
        self._inflight = {}

    async def metadata(self, issuer: str) -> OidcProviderMetadata:
        """The issuer's checked provider metadata; raises ``OidcDiscoveryError``."""
        cached = self._cached.get(issuer)
        if cached is None or not self._fresh(cached):
            loop = asyncio.get_running_loop()
            tasks = self._inflight.setdefault(issuer, weakref.WeakKeyDictionary())
            task = tasks.get(loop)
            if task is None or task.done():
                task = tasks[loop] = loop.create_task(self._load(issuer))
            # Shielded: one caller's cancellation must not cancel the fetch other callers are waiting on.
            cached = await asyncio.shield(task)
        if cached.metadata is None:
            raise OidcDiscoveryError(cached.failure or "OIDC discovery failed")
        return cached.metadata

    def _fresh(self, cached: _Cached) -> bool:
        return time.monotonic() < cached.expires_at

    async def _load(self, issuer: str) -> _Cached:
        try:
            metadata = await self._discover(issuer)
            cached = _Cached(metadata=metadata, failure=None, expires_at=time.monotonic() + self._ttl)
        except OidcDiscoveryUnavailable as exc:
            previous = self._cached.get(issuer)
            retry_at = time.monotonic() + self._failure_cooldown
            if previous is not None and previous.metadata is not None:
                # The issuer could not be reached: its last checked metadata stays in use until the next attempt.
                cached = _Cached(metadata=previous.metadata, failure=str(exc), expires_at=retry_at)
                if self._on_stale_metadata is not None:
                    self._on_stale_metadata(issuer, str(exc))
            else:
                cached = _Cached(metadata=None, failure=str(exc), expires_at=retry_at)
        except OidcDiscoveryError as exc:
            # The issuer now serves a document that fails a check: never keep serving the previous one.
            cached = _Cached(metadata=None, failure=str(exc), expires_at=time.monotonic() + self._failure_cooldown)
        self._cached[issuer] = cached
        return cached

    async def _discover(self, issuer: str) -> OidcProviderMetadata:
        try:
            document = await self._fetch(discovery_url(issuer))
        except Exception as exc:  # noqa: BLE001 - every transport or decoding failure is a discovery failure
            raise OidcDiscoveryUnavailable(f"Discovery document fetch failed: {type(exc).__name__}") from exc
        if not isinstance(document, dict):
            raise OidcDiscoveryError("Discovery document is not a JSON object")
        if document.get("issuer") != issuer:
            raise OidcDiscoveryError("Discovery document issuer does not equal the configured issuer")
        jwks_uri = document.get("jwks_uri")
        if not isinstance(jwks_uri, str) or not jwks_uri:
            raise OidcDiscoveryError("Discovery document has no jwks_uri")
        await check_discovered_url(jwks_uri, field="jwks_uri", allow_private_network=self._allow_private_network())
        return OidcProviderMetadata(
            issuer=issuer,
            jwks_uri=jwks_uri,
            authorization_endpoint=_optional_url(document, "authorization_endpoint"),
            token_endpoint=_optional_url(document, "token_endpoint"),
            document=MappingProxyType(dict(document)),
        )
