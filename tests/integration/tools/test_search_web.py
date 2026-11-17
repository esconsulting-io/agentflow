"""Integration contract for ``search_web`` executed through ``Tool.run``.

Each case runs against real, freshly provisioned and bootstrapped tenant databases with the tenant's Perplexity key
stored through ``TenantExternalApiKeyService``. Perplexity itself is replayed at the HTTP transport layer: an
``httpx.MockTransport`` backs the pooled Perplexity client and serves recorded bodies from
``tests/fixtures/perplexity``. ``search_postgresql_release.json`` is a Search API response for "What is the latest
stable release of PostgreSQL?" with six ranked rows, including a URL-less row and a ``javascript:`` row, so rank order
and row skipping are exercised. The ``real_api`` case calls live Perplexity.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import re
from typing import Any
import uuid

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from agents.tool_defaults import get_system_agent_tool_defaults
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.citations.handles import citation_handle_ordinal
from framework.citations.web_model_view import build_web_search_model_view
from framework.context.tool_context import clear_context
from framework.database.connection import _tenant_database_registry, get_database, tenant_context
from framework.database.migration_models import ConversationCitationHandle
from framework.database.tenant_provisioning import TenantProvisioner
from framework.integrations.perplexity import PERPLEXITY_INTEGRATION_ID, PERPLEXITY_SEARCH_ENDPOINT
from framework.models.executable import Event, EventType
from framework.registry import tool_registry
from framework.services.conversation_service import ConversationService
from framework.services.tenant_external_api_key_service import get_tenant_external_api_key_service
from framework.tools.runtime_context import build_tool_runtime_context
from framework.utils.encryption import get_encryption_service
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.utils.real_data_factory import RealTestDataFactory
from tools.research import search_web as search_web_module
from tools.research.search_web import search_web, search_web_text

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio(loop_scope="module")]

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "perplexity"
_TENANT_PREFIX = "processing-test-search-web-"
_USER_ID = canonical_test_user_id("search-web-integration")
_LIVE_PERPLEXITY_KEY = os.environ.get("PERPLEXITY_API_KEY")
_TEST_ENCRYPTION_KEY = "5e" * 32


def _recorded(name: str) -> dict[str, Any]:
    return json.loads((_FIXTURES / name).read_text())


class RecordedPerplexity:
    """Serve queued recorded responses and record every request the tool sends."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.gate: asyncio.Event | None = None
        self._responses: deque[Callable[[], httpx.Response]] = deque()
        self._request_seen = asyncio.Condition()

    def reply(
        self, status: int, body: dict[str, Any] | str, *, times: int = 1, headers: dict[str, str] | None = None
    ) -> None:
        for _ in range(times):
            if isinstance(body, str):
                self._responses.append(lambda body=body: httpx.Response(status, text=body, headers=headers))
            else:
                self._responses.append(lambda body=body: httpx.Response(status, json=body, headers=headers))

    async def wait_for_requests(self, count: int) -> None:
        async with asyncio.timeout(10), self._request_seen:
            await self._request_seen.wait_for(lambda: len(self.requests) >= count)

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        async with self._request_seen:
            self._request_seen.notify_all()
        if self.gate is not None:
            await self.gate.wait()
        if not self._responses:
            raise AssertionError(f"Unexpected Perplexity request #{len(self.requests)}")
        return self._responses.popleft()()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def tenants() -> AsyncIterator[tuple[str, str]]:
    """Provision, migrate, and bootstrap two disposable tenant databases."""
    if not os.getenv("DATABASE_URL"):
        pytest.fail("search_web integration tests require DATABASE_URL for disposable tenant databases")
    provisioner = TenantProvisioner()
    created: list[str] = []
    try:
        for _ in range(2):
            tenant = f"{_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
            if not await provisioner.create_database(tenant):
                raise RuntimeError(f"Disposable tenant database already exists: {tenant}")
            created.append(tenant)
            await provisioner.run_migrations(tenant)
            async with tenant_context(tenant):
                await bootstrap_tenant(await get_database())
        yield created[0], created[1]
    finally:
        for tenant in created:
            entry = _tenant_database_registry.detach_for_testing(tenant)
            if entry is not None:
                await entry.close()
            await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)


@pytest.fixture(scope="module", autouse=True)
def _tenant_credential_encryption() -> Any:
    """Give tenant credential storage a test-owned encryption key."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ENCRYPTION_KEY", _TEST_ENCRYPTION_KEY)
        get_encryption_service.cache_clear()
        key_service = get_tenant_external_api_key_service()
        patch.setattr(key_service, "_encryption", None)
        yield
    get_encryption_service.cache_clear()


@pytest.fixture(autouse=True)
def _no_platform_perplexity_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a tenant-stored key may authorize a search."""
    monkeypatch.delenv("PERPLEXITY_API_KEY", raising=False)


@pytest_asyncio.fixture(loop_scope="module")
async def tenant_keys(tenants: tuple[str, str]) -> AsyncIterator[dict[str, str]]:
    keys = {tenant: f"pplx-test-{uuid.uuid4().hex}" for tenant in tenants}
    service = get_tenant_external_api_key_service()
    for tenant, key in keys.items():
        await service.save_integration_credentials(
            tenant_id=tenant,
            integration_id=PERPLEXITY_INTEGRATION_ID,
            credentials={"api_key": key},
            user_id=_USER_ID,
        )
    yield keys
    for tenant in keys:
        await service.delete_integration(tenant_id=tenant, integration_id=PERPLEXITY_INTEGRATION_ID, user_id=_USER_ID)


@pytest_asyncio.fixture(loop_scope="module")
async def perplexity() -> AsyncIterator[RecordedPerplexity]:
    recorded = RecordedPerplexity()
    loop = asyncio.get_running_loop()
    previous = search_web_module._http_clients_by_loop.get(loop)
    client = httpx.AsyncClient(transport=httpx.MockTransport(recorded.handle))
    search_web_module._http_clients_by_loop[loop] = client
    try:
        yield recorded
    finally:
        await client.aclose()
        if previous is None:
            search_web_module._http_clients_by_loop.pop(loop, None)
        else:
            search_web_module._http_clients_by_loop[loop] = previous


async def _run_search_web(tenant: str, arguments: dict[str, Any]) -> list[Event]:
    async with tenant_context(tenant):
        set_full_context_fixture(None, tenant, _USER_ID)
        try:
            conversation = await ConversationService.create_conversation(
                owner_user_id=_USER_ID, title="Web citation sources"
            )
            runtime = build_tool_runtime_context(
                call_id=RealTestDataFactory.create_unique_id("search-web-call"),
                conversation_id=conversation.id,
                tenant_id=tenant,
                user_id=_USER_ID,
                agent_id="MainAgent",
            )
            events = [event async for event in search_web.get().run(arguments, runtime=runtime)]
            if not any(event.type == EventType.ERROR for event in events):
                result = _final_result(events)
                db = await get_database()
                async with db.async_session_factory() as session:
                    rows = (
                        await session.scalars(
                            select(ConversationCitationHandle).where(
                                ConversationCitationHandle.conversation_id == conversation.id
                            )
                        )
                    ).all()
                stored = {row.ordinal: row.citation for row in rows}
                assert len(stored) == len(result["sources"])
                for source in result["sources"]:
                    assert stored[citation_handle_ordinal(source["cite"])] == source["citation"]
            return events
        finally:
            clear_context()


def _cited_sources(*sources: dict[str, Any]) -> list[dict[str, Any]]:
    # Every invocation owns a fresh conversation, so source-order allocation starts at c1.
    return [{**source, "cite": f"c{ordinal}"} for ordinal, source in enumerate(sources, 1)]


def _final_result(events: list[Event]) -> dict[str, Any]:
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert errors == []
    results = [
        event.content
        for event in events
        if event.type == EventType.DELTA
        and isinstance(event.content, dict)
        and event.content.get("type") == "search_web_result"
    ]
    assert len(results) == 1
    return results[0]


def _error(events: list[Event]) -> dict[str, Any]:
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert len(errors) == 1
    return errors[0]


def _unique_query(topic: str) -> str:
    return f"{topic} ({RealTestDataFactory.create_unique_id('q')})"


_HOMEPAGE_SOURCE = {
    "date": "2026-09-24",
    "citation": {
        "type": "web",
        "url": "https://www.postgresql.org/?lang=en",
        "title": "PostgreSQL: The world's most advanced open source database",
        "description": (
            "**2026-09-24 - PostgreSQL 19 Beta 4 Released!\n**\nThe PostgreSQL Global Development Group announces "
            "that the 4th\nbeta release of PostgreSQL 19 is now\navailable for download."
        ),
    },
}
_RELEASE_NOTES_SOURCE = {
    "citation": {
        "type": "web",
        "url": "https://www.postgresql.org/docs/release/",
        "title": "Release Notes",
        "description": (
            "Below is the complete archive of release notes for every version of PostgreSQL.\nPostgreSQL 18 - 18.6"
        ),
    },
}
_VERSIONING_SOURCE = {
    "citation": {
        "type": "web",
        "url": "https://www.postgresql.org/support/versioning/",
        "title": "Versioning Policy",
        "description": (
            "The PostgreSQL Global Development Group releases a new major version about once a year. "
            "Current minor for version 18: 18.6"
        ),
    },
}
_ANNOUNCEMENT_SOURCE = {
    "date": "2026-08-13",
    "citation": {
        "type": "web",
        "url": "https://www.postgresql.org/about/news/postgresql-186-1710-1614-1518-and-1423-released-3150/",
        "title": "PostgreSQL 18.6, 17.10, 16.14, 15.18, and 14.23 Released!",
        "description": (
            "The PostgreSQL Global Development Group has released an update to all supported versions of "
            "PostgreSQL, including 18.6."
        ),
    },
}


def _ranked(*sources: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"index": rank, **source} for rank, source in enumerate(sources, 1)]


def _search_result(query: str, sources: list[dict[str, Any]], **fields: Any) -> dict[str, Any]:
    return {
        "type": "search_web_result",
        "query": query,
        "provider": "perplexity",
        "recency": None,
        "published_after": None,
        "sources": sources,
        "content_trust": "untrusted_web",
        **fields,
    }


async def test_search_web_returns_ranked_sources_in_the_standard_shape(
    tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    perplexity: RecordedPerplexity,
) -> None:
    """Fails when the model-facing payload drifts from the standard shape, provider rank order is not kept, an
    uncitable row is not skipped, or the request body sent to the Search API changes."""
    tenant = tenants[0]
    query = _unique_query("What is the latest stable release of PostgreSQL?")
    perplexity.reply(200, _recorded("search_postgresql_release.json"))

    result = _final_result(await _run_search_web(tenant, {"query": query}))

    assert result == _search_result(
        query, _cited_sources(*_ranked(_HOMEPAGE_SOURCE, _RELEASE_NOTES_SOURCE, _VERSIONING_SOURCE))
    )
    assert build_web_search_model_view(result) == {
        **result,
        "sources": [
            {
                "index": source["index"],
                **({"date": source["date"]} if "date" in source else {}),
                "cite": source["cite"],
                "title": source["citation"]["title"],
                "description": source["citation"]["description"],
            }
            for source in result["sources"]
        ],
    }

    [request] = perplexity.requests
    assert str(request.url) == PERPLEXITY_SEARCH_ENDPOINT
    assert request.headers["Authorization"] == f"Bearer {tenant_keys[tenant]}"
    assert json.loads(request.content) == {"query": query, "max_results": 3}


async def test_search_web_skips_rows_without_a_citable_http_url(
    tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    perplexity: RecordedPerplexity,
) -> None:
    """Fails when a URL-less, ``javascript:``, or unparsable row is returned or consumes a rank."""
    payload = _recorded("search_postgresql_release.json")
    payload["results"][0]["url"] = "https://[broken"
    perplexity.reply(200, payload)
    query = _unique_query("malformed source")

    result = _final_result(await _run_search_web(tenants[0], {"query": query, "limit": 5}))

    assert result["sources"] == _cited_sources(
        *_ranked(_RELEASE_NOTES_SOURCE, _VERSIONING_SOURCE, _ANNOUNCEMENT_SOURCE)
    )
    assert json.loads(perplexity.requests[0].content) == {"query": query, "max_results": 5}


@pytest.mark.parametrize(("recency", "days"), [("day", 1), ("week", 7), ("month", 30), ("year", 365)])
async def test_search_web_sends_recency_as_a_published_after_date(
    tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    perplexity: RecordedPerplexity,
    recency: str,
    days: int,
) -> None:
    """Fails when a recency window is not converted to the UTC start date sent as the published-after filter and
    echoed in the result, or when the provider's own recency switch is sent instead."""
    perplexity.reply(200, _recorded("search_postgresql_release.json"))
    query = _unique_query("PostgreSQL release news")

    result = _final_result(await _run_search_web(tenants[0], {"query": query, "recency": recency}))

    published_after = datetime.now(UTC).date() - timedelta(days=days)
    assert (result["recency"], result["published_after"]) == (recency, published_after.isoformat())
    assert json.loads(perplexity.requests[0].content) == {
        "query": query,
        "max_results": 3,
        "search_after_date_filter": published_after.strftime("%m/%d/%Y"),
    }


async def test_search_web_caches_by_tenant_query_limit_and_published_after_date(
    tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    perplexity: RecordedPerplexity,
) -> None:
    """Fails when a repeated search pays the provider again, or when a different limit or date filter is served
    from another search's cache entry."""
    tenant = tenants[0]
    query = _unique_query("latest PostgreSQL release")
    perplexity.reply(200, _recorded("search_postgresql_release.json"), times=3)

    default = _final_result(await _run_search_web(tenant, {"query": query}))
    repeat = _final_result(await _run_search_web(tenant, {"query": f"  {query.upper()} "}))
    wide = _final_result(await _run_search_web(tenant, {"query": query, "limit": 5}))
    recent = _final_result(await _run_search_web(tenant, {"query": query, "recency": "week"}))
    repeat_recent = _final_result(await _run_search_web(tenant, {"query": query, "recency": "week"}))

    assert repeat["sources"] == default["sources"]
    assert len(wide["sources"]) == 4
    assert repeat_recent == recent
    bodies = [json.loads(request.content) for request in perplexity.requests]
    assert [(body["max_results"], body.get("search_after_date_filter")) for body in bodies] == [
        (3, None),
        (5, None),
        (3, (datetime.now(UTC).date() - timedelta(days=7)).strftime("%m/%d/%Y")),
    ]


async def test_search_web_reports_no_results_when_perplexity_finds_nothing(
    tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    perplexity: RecordedPerplexity,
) -> None:
    """Fails when an empty provider result list is not reported with the no_results_found discriminator."""
    query = _unique_query("zqxv plorbnik vemmtrasq")
    perplexity.reply(200, _recorded("search_no_results.json"))

    result = _final_result(await _run_search_web(tenants[0], {"query": query}))

    assert result == _search_result(query, [], no_results_reason="no_results_found")


async def test_search_web_text_returns_the_standard_shape_without_cite_handles(
    tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    perplexity: RecordedPerplexity,
) -> None:
    """Fails when the conversation-free helper drifts from the tool's result shape."""
    tenant = tenants[0]
    query = _unique_query("PostgreSQL company profile")
    perplexity.reply(200, _recorded("search_postgresql_release.json"))

    async with tenant_context(tenant):
        set_full_context_fixture(None, tenant, _USER_ID)
        try:
            result = await search_web_text(query=query, num_results=4)
        finally:
            clear_context()

    assert result == _search_result(
        query, _ranked(_HOMEPAGE_SOURCE, _RELEASE_NOTES_SOURCE, _VERSIONING_SOURCE, _ANNOUNCEMENT_SOURCE)
    )
    assert json.loads(perplexity.requests[0].content) == {"query": query, "max_results": 4}


@pytest.mark.parametrize(
    ("status", "body", "error_type", "is_retryable", "message"),
    [
        (
            401,
            '{"error":"invalid api key"}',
            "CONFIGURATION_ERROR",
            False,
            'Perplexity credentials were rejected: {"error":"invalid api key"}',
        ),
    ],
)
async def test_search_web_maps_non_retried_provider_statuses(
    tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    perplexity: RecordedPerplexity,
    status: int,
    body: str,
    error_type: str,
    is_retryable: bool,
    message: str,
) -> None:
    """Fails when 401 maps to another discriminator or is retried inside the tool."""
    perplexity.reply(status, body)

    error = _error(await _run_search_web(tenants[0], {"query": _unique_query("latest PostgreSQL release")}))

    assert (error["error_type"], error["retryable"], error["error_message"]) == (error_type, is_retryable, message)
    assert len(perplexity.requests) == 1


async def test_search_web_waits_out_429s_then_reports_rate_limited(
    tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    perplexity: RecordedPerplexity,
) -> None:
    """Fails when a 429 is not retried after Retry-After up to the bound before surfacing as RATE_LIMITED."""
    perplexity.reply(429, '{"error":"rate limit"}', times=3, headers={"retry-after": "0"})

    error = _error(await _run_search_web(tenants[0], {"query": _unique_query("latest PostgreSQL release")}))

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "RATE_LIMITED",
        True,
        'Perplexity rate limit exceeded: {"error":"rate limit"}',
    )
    assert len(perplexity.requests) == 3


async def test_search_web_recovers_when_a_429_clears_within_the_retry_bound(
    tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    perplexity: RecordedPerplexity,
) -> None:
    """Fails when a single burst 429 reaches the model instead of being absorbed by the Retry-After wait."""
    perplexity.reply(429, '{"error":"rate limit"}', headers={"retry-after": "0"})
    perplexity.reply(200, _recorded("search_postgresql_release.json"))

    result = _final_result(await _run_search_web(tenants[0], {"query": _unique_query("latest PostgreSQL release")}))

    assert result["sources"] == _cited_sources(*_ranked(_HOMEPAGE_SOURCE, _RELEASE_NOTES_SOURCE, _VERSIONING_SOURCE))
    assert len(perplexity.requests) == 2


async def test_search_web_retries_a_503_once_then_reports_provider_error(
    tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    perplexity: RecordedPerplexity,
) -> None:
    """Fails when a transient 503 is not retried exactly once before surfacing as a retryable PROVIDER_ERROR."""
    perplexity.reply(503, "upstream unavailable", times=2)

    error = _error(await _run_search_web(tenants[0], {"query": _unique_query("latest PostgreSQL release")}))

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "PROVIDER_ERROR",
        True,
        "Perplexity API error: 503 - upstream unavailable",
    )
    assert len(perplexity.requests) == 2


async def test_search_web_recovers_when_the_retry_after_a_503_succeeds(
    tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    perplexity: RecordedPerplexity,
) -> None:
    """Fails when a single transient 503 reaches the model instead of being absorbed by the retry."""
    perplexity.reply(503, "upstream unavailable")
    perplexity.reply(200, _recorded("search_postgresql_release.json"))

    result = _final_result(await _run_search_web(tenants[0], {"query": _unique_query("latest PostgreSQL release")}))

    assert result["sources"] == _cited_sources(*_ranked(_HOMEPAGE_SOURCE, _RELEASE_NOTES_SOURCE, _VERSIONING_SOURCE))
    assert len(perplexity.requests) == 2


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (_recorded("search_malformed_shape.json"), "Perplexity returned an unexpected response shape."),
        ({"id": "recorded-row", "results": ["not an object"]}, "Perplexity returned an unexpected response shape."),
        ('{"results":', "Perplexity returned malformed JSON."),
    ],
)
async def test_search_web_fails_loudly_on_a_malformed_provider_body(
    tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    perplexity: RecordedPerplexity,
    body: dict[str, Any] | str,
    message: str,
) -> None:
    """Fails when a 200 body that breaks the provider contract is reported as an empty search."""
    perplexity.reply(200, body)

    error = _error(await _run_search_web(tenants[0], {"query": _unique_query("latest PostgreSQL release")}))

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "PROVIDER_ERROR",
        True,
        message,
    )


async def test_search_web_without_a_tenant_key_is_a_configuration_error(
    tenants: tuple[str, str],
    perplexity: RecordedPerplexity,
) -> None:
    """Fails when a tenant without a Perplexity key reaches the provider or gets a retryable error."""
    error = _error(await _run_search_web(tenants[1], {"query": _unique_query("latest PostgreSQL release")}))

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "CONFIGURATION_ERROR",
        False,
        "Perplexity key not configured for this tenant - an admin can add it under LLM config / external keys.",
    )
    assert perplexity.requests == []


@pytest.mark.parametrize(
    "arguments",
    [
        {"query": "x" * 1001},
        {"query": "   "},
        {"query": "latest PostgreSQL release", "limit": 11},
        {"query": "latest PostgreSQL release", "recency": "fortnight"},
    ],
)
async def test_search_web_rejects_invalid_arguments_before_calling_perplexity(
    tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    perplexity: RecordedPerplexity,
    arguments: dict[str, Any],
) -> None:
    """Fails when an over-long, blank, out-of-range, or unknown-recency argument reaches the paid provider."""
    error = _error(await _run_search_web(tenants[0], arguments))

    assert (error["error_type"], error["retryable"]) == ("ToolValidationError", False)
    assert perplexity.requests == []


async def test_search_web_dedupes_identical_concurrent_queries_within_one_tenant_only(
    tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    perplexity: RecordedPerplexity,
) -> None:
    """Fails when identical concurrent searches pay twice, or when one tenant's response is reused for another."""
    tenant_a, tenant_b = tenants
    query = _unique_query("latest PostgreSQL release")
    perplexity.gate = asyncio.Event()
    perplexity.reply(200, _recorded("search_postgresql_release.json"), times=2)

    def start(tenant: str) -> Awaitable[list[Event]]:
        return asyncio.create_task(_run_search_web(tenant, {"query": query}))

    first_a = start(tenant_a)
    await perplexity.wait_for_requests(1)
    second_a = start(tenant_a)
    only_b = start(tenant_b)
    await perplexity.wait_for_requests(2)
    perplexity.gate.set()
    results = [_final_result(events) for events in await asyncio.gather(first_a, second_a, only_b)]

    assert results[0] == results[1] == results[2]
    assert sorted(request.headers["Authorization"] for request in perplexity.requests) == sorted(
        [f"Bearer {tenant_keys[tenant_a]}", f"Bearer {tenant_keys[tenant_b]}"]
    )


@pytest.mark.real_api
async def test_search_web_live_perplexity_returns_resolvable_citations(tenants: tuple[str, str]) -> None:
    """Fails when the live Perplexity Search API response no longer projects into the cited-source contract."""
    if not _LIVE_PERPLEXITY_KEY:
        pytest.fail("The real_api search_web case requires PERPLEXITY_API_KEY")
    tenant = tenants[0]
    service = get_tenant_external_api_key_service()
    await service.save_integration_credentials(
        tenant_id=tenant,
        integration_id=PERPLEXITY_INTEGRATION_ID,
        credentials={"api_key": _LIVE_PERPLEXITY_KEY},
        user_id=_USER_ID,
    )
    try:
        query = f"What is the latest stable release of PostgreSQL? ({uuid.uuid4().hex[:6]})"
        result = _final_result(await _run_search_web(tenant, {"query": query, "limit": 3}))
    finally:
        await service.delete_integration(tenant_id=tenant, integration_id=PERPLEXITY_INTEGRATION_ID, user_id=_USER_ID)

    assert result == _search_result(query, result["sources"])
    assert 1 <= len(result["sources"]) <= 3
    assert [source["index"] for source in result["sources"]] == list(range(1, len(result["sources"]) + 1))
    for source in result["sources"]:
        assert source["citation"]["type"] == "web"
        assert source["citation"]["url"].startswith(("https://", "http://"))


_SIBLING_HEDGE = re.compile(r"When you have them: (?P<hedged>[^.]*)\.")


@pytest.mark.parametrize(
    "agent_name", ["MainAgent", "ResearchAgent", "DefaultSubAgent", "ArtifactAuthorAgent", "ModelCouncilAgent"]
)
async def test_search_web_definition_names_unhedged_only_siblings_the_agent_is_offered(
    tenants: tuple[str, str], tenant_keys: dict[str, str], agent_name: str
) -> None:
    """Fails when an agent offered search_web (the tenant has a Perplexity key) reads a sibling tool name outside
    the 'When you have them' clause that the same agent is not offered."""
    async with tenant_context(tenants[0]):
        agent = await DatabaseBackedRegistry(cache_enabled=False).get_agent_by_name(agent_name, use_cache=False)
    assert agent is not None
    definitions = {definition["function"]["name"]: definition for definition in agent.tool_definitions}
    offered = set(definitions)
    assert ("search_web" in offered) == ("search_web" in get_system_agent_tool_defaults()[agent_name])
    if "search_web" not in offered:
        return

    description = definitions["search_web"]["function"]["description"]
    hedge = _SIBLING_HEDGE.search(description)
    assert hedge is not None
    unhedged = description[: hedge.start()] + description[hedge.end() :]
    tool_names = {tool.name for tool in tool_registry.list_all_tools()} - {"search_web"}
    named = {name for name in tool_names if re.search(rf"\b{re.escape(name)}\b", unhedged)}
    assert named <= offered, f"{agent_name} is told to use tools it is not offered: {sorted(named - offered)}"
    assert {"get_url_context", "retrieval"} <= {
        name for name in tool_names if re.search(rf"\b{re.escape(name)}\b", hedge["hedged"])
    }
