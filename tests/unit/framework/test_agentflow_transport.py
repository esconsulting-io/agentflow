import io

import httpx
import pytest

from agentflow import errors
from agentflow._transport import AsyncTransport

pytestmark = [pytest.mark.unit, pytest.mark.regression]


class _TokenStrategy:
    def __init__(self, *, token: str = "stale-token", refreshed_token: str = "fresh-token") -> None:
        self.token = token
        self.refreshed_token = refreshed_token
        self.refresh_calls = 0

    async def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    async def refresh(self) -> None:
        self.refresh_calls += 1
        self.token = self.refreshed_token


async def _new_transport(handler, *, strategy: _TokenStrategy | None = None, max_retries: int = 2) -> AsyncTransport:
    strategy = strategy or _TokenStrategy()
    transport = AsyncTransport(
        endpoint="https://api.useagentflow.test",
        strategy=strategy,
        max_retries=max_retries,
    )
    transport._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=transport.endpoint)
    return transport


@pytest.mark.asyncio
async def test_request_refreshes_once_on_401_then_succeeds():
    strategy = _TokenStrategy()
    auth_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth_headers.append(request.headers.get("Authorization"))
        if len(auth_headers) == 1:
            return httpx.Response(401, request=request, json={"detail": "expired"})
        return httpx.Response(200, request=request, json={"ok": True})

    transport = await _new_transport(handler, strategy=strategy)
    try:
        response = await transport.request("GET", "/api/v1/models")
    finally:
        await transport.aclose()

    assert response.json() == {"ok": True}
    assert strategy.refresh_calls == 1
    assert auth_headers == ["Bearer stale-token", "Bearer fresh-token"]


@pytest.mark.asyncio
async def test_request_retries_429_with_retry_after_delay(monkeypatch: pytest.MonkeyPatch):
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, request=request, headers={"Retry-After": "1.25"}, json={"detail": "slow down"})
        return httpx.Response(200, request=request, json={"ok": True})

    transport = await _new_transport(handler)
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    monkeypatch.setattr("asyncio.sleep", fake_sleep)

    try:
        response = await transport.request("GET", "/api/v1/models")
    finally:
        await transport.aclose()

    assert response.json() == {"ok": True}
    assert calls == 2
    # Retry-After header (1.25s) is honored verbatim; capped only at _MAX_BACKOFF.
    assert sleep_calls == [1.25]


@pytest.mark.asyncio
async def test_request_retries_transport_errors(monkeypatch: pytest.MonkeyPatch):
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("dial failure", request=request)
        return httpx.Response(200, request=request, json={"ok": True})

    transport = await _new_transport(handler)
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    monkeypatch.setattr("asyncio.sleep", fake_sleep)

    try:
        response = await transport.request("GET", "/api/v1/models")
    finally:
        await transport.aclose()

    assert response.json() == {"ok": True}
    assert attempts == 2
    # Exactly one backoff slept between the failed and successful attempt.
    assert len(sleep_calls) == 1
    assert sleep_calls[0] >= 0


@pytest.mark.asyncio
async def test_post_multipart_refreshes_once_on_401_and_uses_multipart_content_type():
    strategy = _TokenStrategy()
    content_types: list[str | None] = []
    auth_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth_headers.append(request.headers.get("Authorization"))
        content_types.append(request.headers.get("Content-Type"))
        if len(auth_headers) == 1:
            return httpx.Response(401, request=request, json={"detail": "expired"})
        return httpx.Response(200, request=request, json={"uploaded": True})

    transport = await _new_transport(handler, strategy=strategy)
    try:
        result = await transport.post_multipart(
            "/api/v1/files/upload",
            files={"file": ("note.txt", io.BytesIO(b"hello"), "text/plain")},
            data={"scope": "tests"},
        )
    finally:
        await transport.aclose()

    assert result == {"uploaded": True}
    assert strategy.refresh_calls == 1
    assert auth_headers == ["Bearer stale-token", "Bearer fresh-token"]
    assert len(content_types) == 2
    assert all(content_type is not None and "multipart/form-data" in content_type for content_type in content_types)
    assert all(content_type is not None and "application/json" not in content_type for content_type in content_types)


@pytest.mark.asyncio
async def test_post_multipart_does_not_retry_non_auth_failures():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, request=request, json={"detail": "temporary failure"})

    strategy = _TokenStrategy()
    transport = await _new_transport(handler, strategy=strategy)
    try:
        with pytest.raises(errors.ServerError, match="temporary failure"):
            await transport.post_multipart(
                "/api/v1/files/upload",
                files={"file": ("note.txt", io.BytesIO(b"hello"), "text/plain")},
            )
    finally:
        await transport.aclose()

    assert calls == 1
    assert strategy.refresh_calls == 0
