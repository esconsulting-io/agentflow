"""One native HTTP attempt and its explicit response/client ownership."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json

import httpx

from agentflow_core.llm.providers.errors import (
    ProviderConnectionError,
    ProviderRequestError,
    ProviderRequestNotSent,
    ProviderTimeoutError,
    raise_for_provider_status,
)
from agentflow_core.model_requests.provider_request import NativeRequestObserver, NativeRequestSnapshot


def provider_auth_headers(extra_headers: Mapping[str, str], *, name: str, value: str) -> dict[str, str]:
    """Resolved credentials own dispatch identity, including case-insensitive HTTP names."""
    if any(header.lower() in {"authorization", "x-api-key"} for header in extra_headers):
        raise ProviderRequestNotSent("Native extra_headers cannot set a credential header")
    return {**extra_headers, name: value}


async def _close(response: httpx.Response | None, client: httpx.AsyncClient, owns_client: bool) -> None:
    try:
        if response is not None:
            await response.aclose()
    finally:
        if owns_client:
            await client.aclose()


@dataclass(frozen=True)
class ProviderHTTPResponse:
    response: httpx.Response
    client: httpx.AsyncClient
    owns_client: bool = False

    async def aclose(self) -> None:
        await _close(self.response, self.client, self.owns_client)


async def open_provider_response(
    client: httpx.AsyncClient,
    build_request: Callable[[httpx.AsyncClient], httpx.Request],
    *,
    provider: str,
    stream: bool,
    owns_client: bool = False,
    before_send: NativeRequestObserver | None = None,
) -> ProviderHTTPResponse:
    """Build and send once; only the actual HTTP rejection supplies status evidence.

    Provider encoding/signing runs inside ownership protection too: a local
    construction failure must not leak an adapter-owned client. Accepted body
    parsing stays with the adapter and never reuses the rejection classifier.
    """
    response = None
    try:
        try:
            outbound = build_request(client)
        except Exception as exc:  # noqa: BLE001 - local encoding/signing failures have definitive spend evidence
            message = str(exc) if isinstance(exc, ProviderRequestError) else f"{provider} request construction failed"
            raise ProviderRequestNotSent(message) from exc
        if before_send is not None:
            # Observe the body already encoded (and, for IAM, signed), never rebuild it or expose headers.
            try:
                body = json.loads(outbound.content)
            except (ValueError, UnicodeError) as exc:
                raise ProviderRequestNotSent(f"{provider} request is not a JSON object") from exc
            if not isinstance(body, dict):
                raise ProviderRequestNotSent("Native chat requires a JSON request object")
            # Observer-owned errors retain their domain type (in particular, root-authority loss).
            await before_send(NativeRequestSnapshot(outbound.method, str(outbound.url), body))
        # Authorization and dispatch evidence belong to this exact destination.
        response = await client.send(outbound, stream=stream, follow_redirects=False)
        raise_for_provider_status(response, provider=provider)
        return ProviderHTTPResponse(response, client, owns_client)
    except BaseException as error:  # noqa: BLE001 - cancellation must release adapter-owned resources
        try:
            await _close(response, client, owns_client)
        finally:
            # Preserve rejection/cancellation truth even if cleanup also fails.
            if isinstance(error, httpx.RequestError):
                if isinstance(error, httpx.TimeoutException):
                    raise ProviderTimeoutError(f"{provider} request timed out") from error
                raise ProviderConnectionError(f"{provider} connection failed") from error
            raise error
