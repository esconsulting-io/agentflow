"""Shared harness for SDK integration tests.

Every test routes the SDK through an in-process ``ASGITransport`` pointed at
the real FastAPI app. The SDK's HTTP layer is exercised end-to-end (auth
headers, error mapping, retries, JSON decoding, Pydantic model validation)
against the real endpoints — no mocked HTTP, no Auth0 round trip, no
separate server process.

``DEV_AUTH_BYPASS`` is flipped on for the session so the SDK's
``DevBypass`` strategy can reach the endpoints without credentials. The
middleware returns a mock dev user with a stable tenant, giving us
deterministic state for tenant-scoped endpoints.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio


@pytest.fixture(scope="session", autouse=True)
def _enable_dev_auth_bypass():
    """Flip ``DEV_AUTH_BYPASS`` on the cached settings object.

    The top-level ``tests/conftest.py`` transitively imports
    ``config.settings`` (via ``framework.database.connection``), which
    freezes the ``Settings()`` instance with ``DEV_AUTH_BYPASS=False``
    before any SDK-local conftest env var set could run. Patching the
    settings attribute directly is the path ``test_smoke`` /
    ``test_auth0_middleware`` already use for the same reason.
    """
    from config import settings as settings_module

    original = settings_module.settings.DEV_AUTH_BYPASS
    settings_module.settings.DEV_AUTH_BYPASS = True
    try:
        yield
    finally:
        settings_module.settings.DEV_AUTH_BYPASS = original


@pytest.fixture(scope="session")
def asgi_app(_enable_dev_auth_bypass):
    """Return the real FastAPI app with its lifespan already executed.

    Heavy dependencies (agent discovery, content discovery, LLM service
    singletons) import at module load, so we pay that cost once per session
    and share it across tests.
    """
    from app.asgi import app

    return app


@pytest_asyncio.fixture
async def sdk_client(asgi_app) -> AsyncIterator[object]:
    """Yield an ``AsyncAgentFlow`` routed through the in-process ASGI app.

    Each test gets its own SDK client so state captured on the client
    (conversations list, defaults, etc.) doesn't leak between tests. The
    underlying ASGI transport is re-created per test too — cheap since it's
    just an in-memory wrapper over the shared app.
    """
    from agentflow import AsyncAgentFlow
    from agentflow._auth import DevBypass

    transport = httpx.ASGITransport(app=asgi_app)
    http_client = httpx.AsyncClient(transport=transport, base_url="http://testserver")
    try:
        async with AsyncAgentFlow(
            endpoint="http://testserver",
            strategy=DevBypass(),
            http_client=http_client,
        ) as client:
            yield client
    finally:
        await http_client.aclose()
