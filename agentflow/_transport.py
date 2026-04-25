"""HTTP transport for the AgentFlow SDK.

Owns auth header injection, error mapping, retries, and SSE streaming. The
transport raises typed errors from `agentflow.errors` and retries transient
failures (408, 429, 5xx, network errors) with exponential backoff + jitter.
SSE streams are not retried since mid-stream resumption is undefined.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import json
import logging
from typing import Any

import httpx
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    RetryError,
    retry_if_exception_type,
    retry_if_result,
    stop_after_attempt,
    wait_exponential_jitter,
)

from agentflow import errors
from agentflow._auth import AuthStrategy

logger = logging.getLogger("agentflow.transport")

DEFAULT_TIMEOUT = 30.0
DEFAULT_MAX_RETRIES = 2
_INITIAL_BACKOFF = 0.5
_MAX_BACKOFF = 8.0
_RETRY_STATUSES = frozenset({408, 429})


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
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.strategy = strategy
        self.timeout = timeout
        self.extra_headers = extra_headers or {}
        self.max_retries = max_retries
        # ``http_client`` lets tests inject an ASGI-backed client that dispatches
        # into the FastAPI app in-process — no socket, no Auth0 round trip.
        # When provided, its lifecycle belongs to the caller; ``aclose`` only
        # closes clients the transport created itself.
        self._client: httpx.AsyncClient | None = http_client
        self._owns_client = http_client is None

    async def _client_handle(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url=self.endpoint,
                timeout=self.timeout,
            )
            self._owns_client = True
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

        def _wait(retry_state: RetryCallState) -> float:
            # Honor Retry-After when the previous attempt produced a response.
            if retry_state.outcome is not None and not retry_state.outcome.failed:
                retry_after = _retry_after(retry_state.outcome.result())
                if retry_after is not None:
                    return min(retry_after, _MAX_BACKOFF)
            return wait_exponential_jitter(initial=_INITIAL_BACKOFF, max=_MAX_BACKOFF)(retry_state)

        response: httpx.Response
        try:
            async for attempt in AsyncRetrying(
                retry=(
                    retry_if_exception_type(httpx.TransportError)
                    | retry_if_result(lambda r: self._is_retryable(r.status_code))
                ),
                wait=_wait,
                stop=stop_after_attempt(budget + 1),
            ):
                with attempt:
                    response = await self._send_once(method, path, params=params, json_body=json_body, headers=headers)
                # ``retry_if_result`` only fires when the operation returned —
                # tell tenacity what we returned so it can decide whether to retry.
                outcome = attempt.retry_state.outcome
                if outcome is not None and not outcome.failed:
                    attempt.retry_state.set_result(response)
        except RetryError as exc:
            last = exc.last_attempt
            if last.failed:
                inner = last.exception()
                if isinstance(inner, httpx.TransportError):
                    raise errors.AgentFlowError(f"Network error: {inner}") from inner
                if inner is not None:
                    raise inner from None
                raise
            response = last.result()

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
        # Pass ``timeout=self.timeout`` per-request so ``with_options(timeout=X)``
        # takes effect even when the underlying ``httpx.AsyncClient`` was
        # injected by the caller (e.g. tests threading an ASGITransport
        # through). Without this, the cloned transport stores the override
        # but the shared client's original timeout wins.
        response = await client.request(
            method,
            path,
            params=params,
            json=json_body,
            headers=merged,
            timeout=self.timeout,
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
                timeout=self.timeout,
            )
        return response

    @staticmethod
    def _is_retryable(status: int) -> bool:
        return status in _RETRY_STATUSES or status >= 500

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
        headers = await self._build_headers()
        headers.pop("Content-Type", None)
        # Pass ``timeout=self.timeout`` per-call so ``with_options(timeout=X)``
        # wins even when the transport is reusing an injected ``http_client``
        # whose own default would otherwise silently apply.
        response = await client.post(path, files=files, data=data, headers=headers, timeout=self.timeout)
        if response.status_code == 401:
            await self.strategy.refresh()
            headers = await self._build_headers()
            headers.pop("Content-Type", None)
            response = await client.post(path, files=files, data=data, headers=headers, timeout=self.timeout)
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
        refreshed = False
        while True:
            async with client.stream(
                method,
                path,
                params=params,
                json=json_body,
                headers=await self._build_headers(),
                # Same reason as ``_send_once``: honor ``with_options(timeout=X)``
                # even when the underlying client was injected with a different
                # default. Note ``self.timeout`` applies to every timeout
                # category (connect/read/write/pool); long-lived streams that
                # need looser limits should construct a fresh transport.
                timeout=self.timeout,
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
        if self._client and not self._client.is_closed and self._owns_client:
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
