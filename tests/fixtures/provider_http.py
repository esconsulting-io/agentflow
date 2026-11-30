"""Offline provider-wire qualification with localhost or explicit mock transports."""

import httpx
import pytest


@pytest.fixture
def block_external_provider_http(monkeypatch):
    send = httpx.AsyncClient.send

    async def offline_send(client, request, **kwargs):
        # Native wire fixtures intentionally retain real provider URLs on a
        # MockTransport; every real socket destination must remain local.
        if not isinstance(client._transport, (httpx.MockTransport, httpx.ASGITransport)) and request.url.host not in {
            "127.0.0.1",
            "localhost",
            "::1",
        }:
            raise AssertionError(f"External provider HTTP blocked: {request.url.host}")
        return await send(client, request, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", offline_send)
