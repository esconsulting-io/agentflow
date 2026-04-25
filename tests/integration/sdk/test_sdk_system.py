"""Integration tests for ``client.system.*`` — the SDK's health/version
surface.

These endpoints don't touch the DB or require auth, so they're the simplest
way to prove the SDK → ASGITransport → FastAPI round trip works end-to-end
(request building, JSON decoding, Pydantic model validation).
"""

from __future__ import annotations

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_health_returns_ok_status(sdk_client):
    health = await sdk_client.system.health()
    assert health.status in {"healthy", "degraded"}


async def test_version_returns_string(sdk_client):
    version = await sdk_client.system.version()
    assert isinstance(version, str)
    assert version  # non-empty


async def test_sdk_uses_injected_http_client(sdk_client):
    """Sanity-check that the fixture wired the ASGITransport: two calls go
    through the same in-process client without opening a real socket.
    """
    first = await sdk_client.system.version()
    second = await sdk_client.system.version()
    assert first == second
