"""`/models` serves a recently confirmed provider model list while one background probe refreshes it.

Runs the real meta router, tenant model policy and credential resolution against a
freshly migrated tenant database. Only AWS (Secrets Manager and the default credential
chain) and the OpenAI model-list HTTP endpoint are replaced.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
import logging

from fastapi import FastAPI
import httpx
from httpx import ASGITransport, AsyncClient
import pytest

from agentflow_core.app.endpoints import meta
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.llm import provider_metadata_http, provider_model_access as access
from agentflow_core.llm.model_registry import get_supported_model_ids
from agentflow_core.observability.enhanced_logger import get_logger
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.tenant_model_policy import use_platform_provider_keys

pytestmark = [pytest.mark.integration, pytest.mark.database]

_OPENAI_ORIGIN = httpx.URL("https://api.openai.com/v1/models").netloc


@dataclass
class _OpenAIModelList:
    """The OpenAI model-list endpoint: one listing per API key, optionally held until released."""

    listings: dict[str, list[str] | int] = field(default_factory=dict)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    received: asyncio.Event = field(default_factory=asyncio.Event)
    requested_keys: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.release.set()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        api_key = request.headers["Authorization"].removeprefix("Bearer ")
        self.requested_keys.append(api_key)
        self.received.set()
        await self.release.wait()
        listing = self.listings[api_key]
        if isinstance(listing, int):
            return httpx.Response(listing, json={"error": {"message": "unavailable"}})
        return httpx.Response(200, json={"object": "list", "data": [{"id": model} for model in listing]})


@pytest.fixture
def openai_model_list(monkeypatch: pytest.MonkeyPatch) -> _OpenAIModelList:
    provider = _OpenAIModelList()
    monkeypatch.setitem(
        provider_metadata_http._clients.clients,
        _OPENAI_ORIGIN,
        httpx.AsyncClient(transport=httpx.MockTransport(provider.handle)),
    )
    return provider


@pytest.fixture
def fresh_provider_list_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start from an empty process cache and make every confirmed list stale on its next read."""
    monkeypatch.setattr(access._access_caches, "probes", OrderedDict())
    monkeypatch.setattr(access, "PROVIDER_MODEL_ACCESS_SUCCESS_TTL_SECONDS", 0.0)
    assert not access._access_caches.inflight


@pytest.fixture
async def models_client(
    owned_tenant: str, fresh_provider_list_cache: None, openai_model_list: _OpenAIModelList
) -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    app.include_router(meta.router)
    app.dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|models-revalidation"),
        email="models@example.com",
        tenant_name=owned_tenant,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client
    openai_model_list.release.set()
    await _settle_refreshes()


async def _settle_refreshes() -> None:
    await asyncio.gather(*access._access_caches.inflight.values(), return_exceptions=True)


async def _openai_models(client: AsyncClient) -> dict[str, dict]:
    response = await client.get("/models")
    assert response.status_code == 200, response.text
    return {model["id"]: model for model in response.json() if model["provider"] == "openai"}


def _catalog_openai_listing() -> list[str]:
    return [model_id.split("/", 1)[1] for model_id in get_supported_model_ids() if model_id.startswith("openai/")]


def _without(listing: list[str], model_id: str) -> list[str]:
    return [bare for bare in listing if bare != model_id.split("/", 1)[1]]


@pytest.fixture
def platform_openai_key(monkeypatch: pytest.MonkeyPatch) -> str:
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY")
    return "test-openai_api_key"


async def test_stale_list_is_served_while_exactly_one_refresh_runs(
    models_client: AsyncClient, openai_model_list: _OpenAIModelList, platform_openai_key: str
) -> None:
    listing = _catalog_openai_listing()
    openai_model_list.listings[platform_openai_key] = listing
    confirmed = await _openai_models(models_client)
    dropped = next(model_id for model_id, model in confirmed.items() if model["providerAccessible"] is True)

    openai_model_list.listings[platform_openai_key] = _without(listing, dropped)
    openai_model_list.release.clear()
    openai_model_list.received.clear()
    concurrent = await asyncio.wait_for(
        asyncio.gather(*(_openai_models(models_client) for _ in range(3))),
        timeout=access.PROVIDER_MODEL_ACCESS_PICKER_DEADLINE_SECONDS,
    )
    await openai_model_list.received.wait()

    assert [served[dropped]["providerAccessible"] for served in concurrent] == [True, True, True]
    assert all(served[dropped]["available"] is True for served in concurrent)
    assert openai_model_list.requested_keys == [platform_openai_key, platform_openai_key]

    refresh = next(iter(access._access_caches.inflight.values()))
    openai_model_list.release.set()
    await refresh
    refreshed = await _openai_models(models_client)

    assert refreshed[dropped]["providerAccessible"] is False
    assert refreshed[dropped]["available"] is False


async def test_stale_lists_are_served_only_to_the_credential_that_confirmed_them(
    models_client: AsyncClient,
    openai_model_list: _OpenAIModelList,
    platform_openai_key: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listing = _catalog_openai_listing()
    openai_model_list.listings[platform_openai_key] = listing
    confirmed = await _openai_models(models_client)
    dropped = next(model_id for model_id, model in confirmed.items() if model["providerAccessible"] is True)

    rotated_key = "test-openai-rotated-key"
    monkeypatch.setenv("OPENAI_API_KEY", rotated_key)
    openai_model_list.listings[rotated_key] = _without(listing, dropped)
    rotated = await _openai_models(models_client)

    assert rotated[dropped]["providerAccessible"] is False
    assert rotated[dropped]["available"] is False
    assert openai_model_list.requested_keys == [platform_openai_key, rotated_key]

    monkeypatch.setenv("OPENAI_API_KEY", platform_openai_key)
    openai_model_list.release.clear()
    restored = await asyncio.wait_for(
        _openai_models(models_client), timeout=access.PROVIDER_MODEL_ACCESS_PICKER_DEADLINE_SECONDS
    )

    assert restored[dropped]["providerAccessible"] is True


async def test_list_past_max_age_blocks_on_a_fresh_probe(
    models_client: AsyncClient,
    openai_model_list: _OpenAIModelList,
    platform_openai_key: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(access, "PROVIDER_MODEL_ACCESS_STALE_MAX_AGE_SECONDS", 0.0)
    listing = _catalog_openai_listing()
    openai_model_list.listings[platform_openai_key] = listing
    confirmed = await _openai_models(models_client)
    dropped = next(model_id for model_id, model in confirmed.items() if model["providerAccessible"] is True)

    openai_model_list.listings[platform_openai_key] = _without(listing, dropped)
    openai_model_list.release.clear()
    openai_model_list.received.clear()
    request = asyncio.create_task(_openai_models(models_client))
    await openai_model_list.received.wait()
    await asyncio.sleep(0)

    assert not request.done()
    openai_model_list.release.set()
    served = await request

    assert served[dropped]["providerAccessible"] is False
    assert served[dropped]["available"] is False


async def test_failed_refresh_is_logged_and_ends_stale_serving(
    models_client: AsyncClient,
    openai_model_list: _OpenAIModelList,
    platform_openai_key: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    listing = _catalog_openai_listing()
    openai_model_list.listings[platform_openai_key] = listing
    confirmed = await _openai_models(models_client)
    dropped = next(model_id for model_id, model in confirmed.items() if model["providerAccessible"] is True)

    openai_model_list.listings[platform_openai_key] = 503
    enhanced_logger = get_logger().logger
    enhanced_logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.WARNING, logger=enhanced_logger.name):
            stale = await _openai_models(models_client)
            await _settle_refreshes()
    finally:
        enhanced_logger.removeHandler(caplog.handler)
    after_failure = await models_client.get("/models")

    assert stale[dropped]["providerAccessible"] is True
    [failure] = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "model_access.provider_list_refresh_failed"
    ]
    assert failure.data["provider"] == "openai"
    assert after_failure.status_code == 503
    assert after_failure.json()["detail"] == "Model access verification is temporarily unavailable. Please retry."


async def test_rejection_found_by_a_refresh_replaces_the_list_and_is_never_served_stale(
    models_client: AsyncClient, openai_model_list: _OpenAIModelList, platform_openai_key: str
) -> None:
    listing = _catalog_openai_listing()
    openai_model_list.listings[platform_openai_key] = listing
    await _openai_models(models_client)

    openai_model_list.listings[platform_openai_key] = 401
    stale = await _openai_models(models_client)
    await _settle_refreshes()
    assert stale and all(model["providerAccessible"] is True for model in stale.values())

    openai_model_list.listings[platform_openai_key] = listing
    openai_model_list.release.clear()
    openai_model_list.received.clear()
    request = asyncio.create_task(_openai_models(models_client))
    await openai_model_list.received.wait()
    await asyncio.sleep(0)

    assert not request.done()
    openai_model_list.release.set()
    recovered = await request

    assert all(model["providerAccessible"] is True for model in recovered.values())
    assert openai_model_list.requested_keys == [platform_openai_key] * 3
