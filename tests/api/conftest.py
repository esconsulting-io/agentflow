"""Shared fixtures for the in-process API tests."""

from collections.abc import AsyncIterator

from httpx import ASGITransport, AsyncClient
import pytest

from agentflow_core.app.asgi import app


@pytest.fixture
async def asgi_client() -> AsyncIterator[AsyncClient]:
    """A client on the full ASGI app; each test overrides the auth dependencies it needs."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
