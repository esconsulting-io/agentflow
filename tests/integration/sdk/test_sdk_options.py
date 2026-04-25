"""Integration tests for ``client.with_options(...)`` overrides.

The interesting path is the one where a caller injected their own
``httpx.AsyncClient`` (e.g. to thread an ``ASGITransport`` through for
testing). ``with_options`` reuses the injected client but stores its own
``timeout`` — the request must respect that per-call override, not the
shared client's default, or a test that passes ``timeout=0.001`` would
silently act like the call had no timeout at all.
"""

from __future__ import annotations

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_with_options_timeout_reaches_request(sdk_client, monkeypatch):
    """``with_options(timeout=X)`` must apply to the per-request timeout
    even when the transport reuses an injected ``http_client``. Spy on
    the underlying ``AsyncClient.request`` to verify the override reaches
    the actual HTTP call — a regression where the cloned transport
    stored the value but dropped it on send would be invisible to an
    in-process ASGI test that can't actually experience a short timeout.
    """
    client = sdk_client.with_options(timeout=0.25)

    captured: list[object] = []
    original_request = client._transport._client.request

    async def _spy(*args, **kwargs):
        captured.append(kwargs.get("timeout"))
        return await original_request(*args, **kwargs)

    monkeypatch.setattr(client._transport._client, "request", _spy)

    await client.system.version()
    assert captured, "transport.request was never called"
    assert captured[0] == 0.25, (
        f"with_options(timeout=0.25) should reach the underlying client.request but got timeout={captured[0]!r}"
    )


async def test_with_options_timeout_reaches_post_multipart(sdk_client, monkeypatch):
    """Same contract for ``post_multipart`` — the multipart upload path
    goes through ``client.post`` instead of ``client.request`` and needs
    its own ``timeout=`` kwarg, or a ``with_options`` override silently
    reverts to the shared injected client's default on file uploads.
    """
    client = sdk_client.with_options(timeout=0.25)

    captured: list[object] = []

    async def _spy(*args, **kwargs):
        captured.append(kwargs.get("timeout"))

        class _Fake:
            status_code = 200

            def json(self):
                return {"ok": True}

        return _Fake()

    monkeypatch.setattr(client._transport._client, "post", _spy)

    await client._transport.post_multipart(
        "/api/v1/nonexistent",
        files={"f": ("x.bin", b"x", "application/octet-stream")},
    )
    assert captured == [0.25]


async def test_with_options_timeout_reaches_stream_sse(sdk_client, monkeypatch):
    """Same contract for ``stream_sse`` — the streaming path goes through
    ``client.stream`` with its own timeout kwarg. A regression would let
    long-lived streams silently honor the injected client's default
    instead of the ``with_options`` override.
    """
    from contextlib import asynccontextmanager

    client = sdk_client.with_options(timeout=0.25)

    captured: list[object] = []

    @asynccontextmanager
    async def _fake_stream(*args, **kwargs):
        captured.append(kwargs.get("timeout"))

        class _FakeResp:
            status_code = 200

            async def aread(self):
                return b""

            async def aiter_lines(self):
                if False:
                    yield ""  # make this an async generator
                return

        yield _FakeResp()

    monkeypatch.setattr(client._transport._client, "stream", _fake_stream)

    async for _ in client._transport.stream_sse("POST", "/api/v1/nonexistent"):
        pass
    assert captured == [0.25]
