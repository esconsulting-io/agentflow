"""HTTP transport for the AgentFlow SDK.

Owns auth header injection, error mapping, retries, and SSE streaming. The
transport raises typed errors from `agentflow.errors` and retries transient
failures (408, 429, 5xx, network errors) with exponential backoff + jitter.
SSE streams are not retried since mid-stream resumption is undefined.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
import logging
import random
from typing import Any

import httpx

from agentflow import errors
from agentflow._auth import AuthStrategy

logger = logging.getLogger("agentflow.transport")

DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_RETRIES = 2
_INITIAL_BACKOFF = 0.5
_MAX_BACKOFF = 8.0
_RETRY_STATUSES = frozenset({408, 429})


# Endpoints that bypass the ``/api/v1`` prefix: root / liveness / readiness
# probes, and machine-to-machine ``/internal/*`` paths. Everything else the
# SDK calls migrates to the versioned customer-facing surface introduced
# by the AgentFlow URL-alias rollout.
_UNVERSIONED_EXACT: frozenset[str] = frozenset({"/", "/health", "/ready"})


def _normalize_path(path: str) -> str:
    """Rewrite an SDK-internal path onto the ``/api/v1`` surface.

    The transport owns this rewrite so each resource can keep its legacy
    path strings in-source (e.g. ``"/skills"``, ``"/api/approvals/…"``)
    while every outbound request reaches the customer-facing versioned
    endpoints. When the SDK deprecates unversioned routes entirely, this
    helper becomes the single place to flip defaults.
    """
    if not path.startswith("/"):
        path = "/" + path
    if path.startswith("/api/v1/") or path == "/api/v1":
        return path
    if path in _UNVERSIONED_EXACT or path.startswith("/internal/"):
        return path
    if path.startswith("/api/"):
        return "/api/v1/" + path[len("/api/") :]
    return "/api/v1" + path


class AsyncTransport:
    """Async HTTP transport bound to a single tenant principal."""

    def __init__(
        self,
        *,
        endpoint: str,
        strategy: AuthStrategy,
        timeout: float = DEFAULT_TIMEOUT,
        extra_headers: dict[str, str] | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.strategy = strategy
        self.timeout = timeout
        self.extra_headers = extra_headers or {}
        self.max_retries = max_retries
        self._client: httpx.AsyncClient | None = None

    async def _client_handle(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=self.endpoint,
                timeout=self.timeout,
            )
        return self._client

    async def _build_headers(self, override: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        headers.update(await self.strategy.headers())
        headers.update(self.extra_headers)
        if override:
            headers.update(override)
        return headers

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        max_retries: int | None = None,
    ) -> httpx.Response:
        budget = self.max_retries if max_retries is None else max_retries
        path = _normalize_path(path)
        attempt = 0
        while True:
            attempt += 1
            try:
                response = await self._send_once(method, path, params=params, json_body=json_body, headers=headers)
            except httpx.TransportError as exc:
                if attempt > budget:
                    raise errors.AgentFlowError(f"Network error: {exc}") from exc
                await self._sleep_backoff(attempt)
                continue
            if self._is_retryable(response.status_code) and attempt <= budget:
                await self._sleep_backoff(attempt, retry_after=_retry_after(response))
                continue
            if response.status_code >= 400:
                self._raise_for_status(response)
            return response

    async def _send_once(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None,
        json_body: Any,
        headers: dict[str, str] | None,
    ) -> httpx.Response:
        client = await self._client_handle()
        merged = await self._build_headers(headers)
        response = await client.request(
            method,
            path,
            params=params,
            json=json_body,
            headers=merged,
        )
        if response.status_code == 401:
            await self.strategy.refresh()
            merged = await self._build_headers(headers)
            response = await client.request(
                method,
                path,
                params=params,
                json=json_body,
                headers=merged,
            )
        return response

    @staticmethod
    def _is_retryable(status: int) -> bool:
        return status in _RETRY_STATUSES or status >= 500

    async def _sleep_backoff(self, attempt: int, *, retry_after: float | None = None) -> None:
        if retry_after is not None:
            delay = min(retry_after, _MAX_BACKOFF)
        else:
            base = min(_INITIAL_BACKOFF * (2 ** (attempt - 1)), _MAX_BACKOFF)
            delay = base * random.uniform(0.5, 1.5)
        await asyncio.sleep(delay)

    def _raise_for_status(self, response: httpx.Response) -> None:
        status = response.status_code
        detail = self._extract_detail(response)
        if status == 401:
            raise errors.AuthenticationError(detail or "Unauthorized", status_code=status, response=response)
        if status == 403:
            raise errors.PermissionDeniedError(detail or "Forbidden", status_code=status, response=response)
        if status == 404:
            raise errors.NotFoundError(detail or "Not found", status_code=status, response=response)
        if status == 409:
            raise errors.ConflictError(detail or "Conflict", status_code=status, response=response)
        if status == 429:
            raise errors.RateLimitError(
                detail or "Rate limited",
                status_code=status,
                response=response,
                retry_after=_retry_after(response),
            )
        if status >= 500:
            raise errors.ServerError(detail or "Server error", status_code=status, response=response)
        raise errors.AgentFlowError(detail or f"HTTP {status}", status_code=status, response=response)

    @staticmethod
    def _extract_detail(response: httpx.Response) -> str:
        try:
            data = response.json()
        except json.JSONDecodeError:
            return response.text
        if isinstance(data, dict):
            detail = data.get("detail") or data.get("message")
            if isinstance(detail, str):
                return detail
        return response.text

    async def get_json(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        return (await self.request("GET", path, params=params)).json()

    async def post_json(self, path: str, *, json_body: Any = None) -> Any:
        return (await self.request("POST", path, json_body=json_body)).json()

    async def put_json(self, path: str, *, json_body: Any = None) -> Any:
        return (await self.request("PUT", path, json_body=json_body)).json()

    async def patch_json(self, path: str, *, json_body: Any = None) -> Any:
        return (await self.request("PATCH", path, json_body=json_body)).json()

    async def delete_json(self, path: str) -> Any:
        return (await self.request("DELETE", path)).json()

    async def post_multipart(
        self,
        path: str,
        *,
        files: dict[str, tuple[str, Any, str]],
        data: dict[str, str] | None = None,
    ) -> Any:
        """POST a multipart/form-data body and return parsed JSON.

        httpx sets the multipart Content-Type itself; we strip ours so it can.
        Supports a single 401-refresh retry but no general retry loop — file
        handles are consumed on the first attempt and cannot be rewound
        generically, so retrying would silently upload zero bytes.
        """
        client = await self._client_handle()
        path = _normalize_path(path)
        headers = await self._build_headers()
        headers.pop("Content-Type", None)
        response = await client.post(path, files=files, data=data, headers=headers)
        if response.status_code == 401:
            await self.strategy.refresh()
            headers = await self._build_headers()
            headers.pop("Content-Type", None)
            response = await client.post(path, files=files, data=data, headers=headers)
        if response.status_code >= 400:
            self._raise_for_status(response)
        return response.json()

    async def stream_sse(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Open an SSE stream and yield decoded `data:` payloads.

        On a 401 at connection time we refresh the auth strategy once and retry.
        Mid-stream failures bubble up; SSE resumption is undefined.
        """
        client = await self._client_handle()
        path = _normalize_path(path)
        refreshed = False
        while True:
            async with client.stream(
                method,
                path,
                params=params,
                json=json_body,
                headers=await self._build_headers(),
            ) as response:
                if response.status_code == 401 and not refreshed:
                    await response.aread()
                    await self.strategy.refresh()
                    refreshed = True
                    continue
                if response.status_code >= 400:
                    await response.aread()
                    self._raise_for_status(response)
                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    payload = line[6:]
                    if payload == "[DONE]":
                        return
                    try:
                        yield json.loads(payload)
                    except json.JSONDecodeError:
                        logger.debug("Skipping non-JSON SSE line: %s", payload[:120])
                return

    async def aclose(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None


def _retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


__all__ = ["AsyncTransport", "DEFAULT_MAX_RETRIES", "DEFAULT_TIMEOUT"]
