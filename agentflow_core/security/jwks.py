"""Async JWKS signing-key cache: token verification without a thread.

``jwt.PyJWKClient`` fetches the key set with blocking ``urllib``, so every caller on the event loop had to push it
through the shared default executor, where long S3 transfers could starve authentication. ``AsyncJwksCache`` fetches
the set on the loop through the caller's ``fetch`` (the owner passes the shared ``httpx`` pool; security is a
foundation unit and does not import it) and keeps the parsed keys by ``kid``. A cached kid costs a dict
lookup; an unknown kid refreshes the set at most once per ``refresh_cooldown`` (key rotation, without letting forged
kids turn every request into a fetch). Errors are PyJWT's own (``PyJWKClientError``, ``PyJWKClientConnectionError``),
so callers' existing mappings to 401/503 keep working.

Cache contract: one instance per JWKS URL, per process; key = ``kid``; bounded by the key set the issuer publishes
(replaced wholesale on refresh); a known kid is kept until a refresh no longer lists it; ``clear()`` is the test reset.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import time
from typing import Any
import weakref

import jwt
from jwt import PyJWK, PyJWKClientConnectionError, PyJWKClientError, PyJWKSet

JwksFetch = Callable[[str], Awaitable[dict[str, Any]]]

_DEFAULT_REFRESH_COOLDOWN_SECONDS = 30.0


class AsyncJwksCache:
    """Signing keys from one JWKS URL, fetched on the event loop and cached per ``kid``."""

    def __init__(
        self,
        url: str,
        *,
        fetch: JwksFetch,
        refresh_cooldown: float = _DEFAULT_REFRESH_COOLDOWN_SECONDS,
    ) -> None:
        self.url = url.strip()
        self._fetch = fetch
        self._refresh_cooldown = refresh_cooldown
        self._keys: dict[str, PyJWK] = {}
        self._last_refresh: float | None = None
        # One refresh in flight per event loop: concurrent misses share it. Keyed by loop because a task cannot be
        # awaited from another loop (test clients run several).
        self._inflight: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Task[None]] = (
            weakref.WeakKeyDictionary()
        )

    def clear(self) -> None:
        self._keys = {}
        self._last_refresh = None
        self._inflight.clear()

    async def signing_key(self, token: str) -> PyJWK:
        """The key that signed ``token`` (by its header ``kid``); the same contract as
        ``PyJWKClient.get_signing_key_from_jwt``."""
        kid = jwt.get_unverified_header(token).get("kid")
        key = self._keys.get(kid) if isinstance(kid, str) else None
        if key is not None:
            return key
        cooling_down = self._last_refresh is not None and time.monotonic() - self._last_refresh < self._refresh_cooldown
        if not cooling_down or not self._keys:
            await self._refresh()
            key = self._keys.get(kid) if isinstance(kid, str) else None
        if key is None:
            raise PyJWKClientError(f'Unable to find a signing key that matches: "{kid}"')
        return key

    async def _refresh(self) -> None:
        loop = asyncio.get_running_loop()
        task = self._inflight.get(loop)
        if task is None or task.done():
            task = loop.create_task(self._load())
            self._inflight[loop] = task
        # Shielded: one caller's cancellation must not cancel the fetch other callers are waiting on.
        await asyncio.shield(task)

    async def _load(self) -> None:
        try:
            payload = await self._fetch(self.url)
        except Exception as exc:  # noqa: BLE001 - every transport failure is PyJWT's connection error to callers
            raise PyJWKClientConnectionError(f'Fail to fetch data from the url, err: "{exc}"') from exc
        try:
            key_set = PyJWKSet.from_dict(payload)
        except jwt.PyJWTError as exc:
            raise PyJWKClientError(f"The JWKS endpoint did not return a usable key set: {exc}") from exc
        self._keys = {key.key_id: key for key in key_set.keys if key.key_id and key.public_key_use in ("sig", None)}
        self._last_refresh = time.monotonic()
        if not self._keys:
            raise PyJWKClientError("The JWKS endpoint did not contain any signing keys")
