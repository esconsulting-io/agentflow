"""Integration contract for ``search_web`` executed through ``Tool.run``.

Each case runs against real, freshly provisioned and bootstrapped tenant databases with the tenant's web search keys
stored through ``TenantExternalApiKeyService`` and the tenant's provider selection stored in ``tenant_config``. Every
provider is replayed at the HTTP transport layer: an ``httpx.MockTransport`` backs the pooled search client and
serves bodies from ``tests/fixtures/<provider>``. ``search_postgresql_release.json`` is, per provider, a search
response shaped by that provider's documented contract for "What is the latest stable release of PostgreSQL?" with
six ranked rows, including a URL-less row and a ``javascript:`` row, so rank order and row skipping are exercised.
The Perplexity body is recorded; the Exa and Parallel bodies are synthetic. The ``real_api`` case calls live
Perplexity.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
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

from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.bundled.agents.tool_defaults import get_system_agent_tool_defaults
from agentflow_core.bundled.tools.research.search_web import search_web
from agentflow_core.citations.handles import citation_handle_ordinal
from agentflow_core.citations.web_model_view import build_web_search_model_view
from agentflow_core.context.tool_context import clear_context, current_request_cache
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import _tenant_database_registry, get_database, tenant_context
from agentflow_core.database.migration_models import ConversationCitationHandle
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.integrations import web_search as web_search_selection, web_search_client
from agentflow_core.integrations.web_search_client import search_web_text
from agentflow_core.integrations.web_search_providers.contract import EXCERPT_TARGET_CHARS
from agentflow_core.integrations.web_search_providers.exa import EXA_SEARCH_ENDPOINT
from agentflow_core.integrations.web_search_providers.parallel import PARALLEL_SEARCH_ENDPOINT
from agentflow_core.integrations.web_search_providers.perplexity import PERPLEXITY_SEARCH_ENDPOINT
from agentflow_core.models.executable import Event, EventType
from agentflow_core.settings.tenant_config_service import set_tenant_web_search_provider
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.fixtures.session_database import clone_migrated_tenant
from tests.fixtures.workspace_keys import (
    connection_encryption_key,
    converge_platform_keys,
    delete_workspace_key,
    store_workspace_key,
)
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio(loop_scope="module"),
    pytest.mark.usefixtures("short_retry_backoff"),
]

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
_TENANT_PREFIX = "processing-test-search-web-"
_USER_ID = canonical_test_user_id("search-web-integration")
_LIVE_PERPLEXITY_KEY = os.environ.get("PERPLEXITY_API_KEY")
_TEST_ENCRYPTION_KEY = "5e" * 32
_PROVIDERS = ("perplexity", "exa", "parallel")
_DISPLAY_NAMES = {"perplexity": "Perplexity", "exa": "Exa", "parallel": "Parallel"}
_ENDPOINTS = {
    "perplexity": PERPLEXITY_SEARCH_ENDPOINT,
    "exa": EXA_SEARCH_ENDPOINT,
    "parallel": PARALLEL_SEARCH_ENDPOINT,
}
_PLATFORM_ENV_VARS = {"perplexity": "PERPLEXITY_API_KEY", "exa": "EXA_API_KEY", "parallel": "PARALLEL_API_KEY"}


def _recorded(name: str, provider: str = "perplexity") -> dict[str, Any]:
    return json.loads((_FIXTURES / provider / name).read_text())


class RecordedProvider:
    """Serve queued responses and record every request the tool sends to any search endpoint."""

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
            raise AssertionError(f"Unexpected search request #{len(self.requests)}")
        return self._responses.popleft()()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def search_tenants() -> AsyncIterator[tuple[str, str]]:
    """Provision, migrate, and bootstrap two disposable tenant databases."""
    if not os.getenv("DATABASE_URL"):
        pytest.fail("search_web integration tests require DATABASE_URL for disposable tenant databases")
    clear_context()
    provisioner = TenantProvisioner()
    created: list[str] = []
    try:
        for _ in range(2):
            tenant = f"{_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
            await clone_migrated_tenant(tenant)
            created.append(tenant)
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
    with connection_encryption_key(_TEST_ENCRYPTION_KEY):
        yield


@pytest.fixture(autouse=True)
def _no_platform_web_search_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only keys and a deployment default a case configures may decide a search."""
    for env_var in _PLATFORM_ENV_VARS.values():
        monkeypatch.delenv(env_var, raising=False)
    monkeypatch.setattr(web_search_selection, "WEB_SEARCH_PROVIDER", None)


ConfigureWebSearch = Callable[..., Awaitable[dict[str, str]]]


@pytest_asyncio.fixture(loop_scope="module")
async def configure_web_search(search_tenants: tuple[str, str]) -> AsyncIterator[ConfigureWebSearch]:
    """Store exactly the given providers' tenant keys and the provider selection; reset both tenants afterwards."""

    async def configure(tenant: str, providers: tuple[str, ...], *, selected: str | None = None) -> dict[str, str]:
        keys = {provider: f"{provider}-test-{uuid.uuid4().hex}" for provider in providers}
        for provider in _PROVIDERS:
            if provider in keys:
                await store_workspace_key(tenant, provider, {"api_key": keys[provider]})
            else:
                await delete_workspace_key(tenant, provider)
        await converge_platform_keys(tenant)
        async with tenant_context(tenant):
            await set_tenant_web_search_provider(selected, updated_by=_USER_ID)
        return keys

    yield configure
    for tenant in search_tenants:
        await configure(tenant, ())


@pytest_asyncio.fixture(loop_scope="module")
async def tenant_keys(search_tenants: tuple[str, str], configure_web_search: ConfigureWebSearch) -> dict[str, str]:
    """Both tenants search with their own Perplexity key."""
    return {tenant: (await configure_web_search(tenant, ("perplexity",)))["perplexity"] for tenant in search_tenants}


@pytest_asyncio.fixture(loop_scope="module")
async def provider_http() -> AsyncIterator[RecordedProvider]:
    recorded = RecordedProvider()
    loop = asyncio.get_running_loop()
    previous = web_search_client._http_clients.clients.get(loop)
    client = httpx.AsyncClient(transport=httpx.MockTransport(recorded.handle))
    web_search_client._http_clients.clients[loop] = client
    try:
        yield recorded
    finally:
        await client.aclose()
        if previous is None:
            web_search_client._http_clients.clients.pop(loop, None)
        else:
            web_search_client._http_clients.clients[loop] = previous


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


def _source(url: str, title: str, description: str, source_date: str | None = None) -> dict[str, Any]:
    source: dict[str, Any] = {} if source_date is None else {"date": source_date}
    source["citation"] = {"type": "web", "url": url, "title": title, "description": description}
    return source


_HOMEPAGE_URL = "https://www.postgresql.org/?lang=en"
_HOMEPAGE_TITLE = "PostgreSQL: The world's most advanced open source database"
_RELEASE_NOTES_URL = "https://www.postgresql.org/docs/release/"
_VERSIONING_URL = "https://www.postgresql.org/support/versioning/"
_ANNOUNCEMENT_URL = "https://www.postgresql.org/about/news/postgresql-186-1710-1614-1518-and-1423-released-3150/"
_ANNOUNCEMENT_TITLE = "PostgreSQL 18.6, 17.10, 16.14, 15.18, and 14.23 Released!"
_ANNOUNCEMENT_TEXT = (
    "The PostgreSQL Global Development Group has released an update to all supported versions of PostgreSQL, "
    "including 18.6."
)
_BETA_TEXT = (
    "The PostgreSQL Global Development Group announces that the 4th beta release of PostgreSQL 19 is now available "
    "for download."
)
_YEARLY_TEXT = "The PostgreSQL Global Development Group releases a new major version about once a year."
_ARCHIVE_TEXT = "Below is the complete archive of release notes for every version of PostgreSQL."

# The four citable rows of each provider's fixture, in rank order, projected into the standard source shape.
_STANDARD_SOURCES: dict[str, tuple[dict[str, Any], ...]] = {
    "perplexity": (
        _source(
            _HOMEPAGE_URL,
            _HOMEPAGE_TITLE,
            "**2026-09-24 - PostgreSQL 19 Beta 4 Released!\n**\nThe PostgreSQL Global Development Group announces "
            "that the 4th\nbeta release of PostgreSQL 19 is now\navailable for download.",
            "2026-09-24",
        ),
        _source(_RELEASE_NOTES_URL, "Release Notes", f"{_ARCHIVE_TEXT}\nPostgreSQL 18 - 18.6"),
        _source(_VERSIONING_URL, "Versioning Policy", f"{_YEARLY_TEXT} Current minor for version 18: 18.6"),
        _source(_ANNOUNCEMENT_URL, _ANNOUNCEMENT_TITLE, _ANNOUNCEMENT_TEXT, "2026-08-13"),
    ),
    "exa": (
        _source(
            _HOMEPAGE_URL,
            _HOMEPAGE_TITLE,
            f"2026-09-24 - PostgreSQL 19 Beta 4 Released!\n\n{_BETA_TEXT}",
            "2026-09-24T00:00:00.000Z",
        ),
        _source(_RELEASE_NOTES_URL, "Release Notes", f"{_ARCHIVE_TEXT} PostgreSQL 18 - 18.6"),
        _source(_VERSIONING_URL, "Versioning Policy", f"{_YEARLY_TEXT}\n\nCurrent minor for version 18: 18.6"),
        _source(_ANNOUNCEMENT_URL, _ANNOUNCEMENT_TITLE, _ANNOUNCEMENT_TEXT, "2026-08-13T00:00:00.000Z"),
    ),
    "parallel": (
        _source(
            _HOMEPAGE_URL,
            _HOMEPAGE_TITLE,
            f"**2026-09-24 - PostgreSQL 19 Beta 4 Released!**\n\n{_BETA_TEXT}",
            "2026-09-24",
        ),
        _source(_RELEASE_NOTES_URL, "Release Notes", f"{_ARCHIVE_TEXT}\nPostgreSQL 18 - 18.6"),
        _source(_VERSIONING_URL, "Versioning Policy", f"{_YEARLY_TEXT} Current minor for version 18: 18.6"),
        _source(_ANNOUNCEMENT_URL, _ANNOUNCEMENT_TITLE, _ANNOUNCEMENT_TEXT, "2026-08-13"),
    ),
}
_HOMEPAGE_SOURCE, _RELEASE_NOTES_SOURCE, _VERSIONING_SOURCE, _ANNOUNCEMENT_SOURCE = _STANDARD_SOURCES["perplexity"]


def _expected_request_body(provider: str, query: str, limit: int, published_after: date | None = None) -> dict:
    """Each provider's documented search body for the standard request meaning."""
    if provider == "perplexity":
        body: dict[str, Any] = {"query": query, "max_results": limit, "search_type": "web"}
        if published_after is not None:
            body["search_after_date_filter"] = published_after.strftime("%m/%d/%Y")
        return body
    if provider == "exa":
        body = {
            "query": query,
            "type": "auto",
            "numResults": limit,
            "contents": {"highlights": {"maxCharacters": EXCERPT_TARGET_CHARS}},
        }
        if published_after is not None:
            body["startPublishedDate"] = f"{published_after.isoformat()}T00:00:00.000Z"
        return body
    advanced_settings: dict[str, Any] = {"max_results": limit}
    if published_after is not None:
        advanced_settings["source_policy"] = {"after_date": published_after.isoformat()}
    return {
        "objective": query,
        "search_queries": [query],
        "mode": "advanced",
        "max_chars_total": EXCERPT_TARGET_CHARS * limit,
        "advanced_settings": advanced_settings,
    }


def _expected_auth_header(provider: str, key: str) -> tuple[str, str]:
    if provider == "perplexity":
        return "Authorization", f"Bearer {key}"
    return "x-api-key", key


def _ranked(*sources: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"index": rank, **source} for rank, source in enumerate(sources, 1)]


def _search_result(
    query: str, sources: list[dict[str, Any]], *, provider: str = "perplexity", **fields: Any
) -> dict[str, Any]:
    return {
        "type": "search_web_result",
        "query": query,
        "provider": provider,
        "recency": None,
        "published_after": None,
        "sources": sources,
        "content_trust": "untrusted_web",
        **fields,
    }


@pytest.mark.parametrize("provider", _PROVIDERS)
async def test_search_web_returns_each_providers_ranked_sources_in_the_standard_shape(
    search_tenants: tuple[str, str],
    configure_web_search: ConfigureWebSearch,
    provider_http: RecordedProvider,
    provider: str,
) -> None:
    """Fails when a provider's request (endpoint, auth header, body) drifts from its documented standard search, or
    its response is not projected into the standard shape in rank order with uncitable rows skipped."""
    tenant = search_tenants[0]
    keys = await configure_web_search(tenant, (provider,))
    query = _unique_query("What is the latest stable release of PostgreSQL?")
    provider_http.reply(200, _recorded("search_postgresql_release.json", provider))

    events = await _run_search_web(tenant, {"query": query})

    result = _final_result(events)
    assert result == _search_result(
        query, _cited_sources(*_ranked(*_STANDARD_SOURCES[provider][:3])), provider=provider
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
    assert [
        (event.content["phase"], event.content["engine"])
        for event in events
        if isinstance(event.content, dict) and "engine" in event.content
    ] == [("requesting", provider), ("received_results", provider)]
    [request] = provider_http.requests
    auth_header, auth_value = _expected_auth_header(provider, keys[provider])
    assert (str(request.url), request.headers[auth_header]) == (_ENDPOINTS[provider], auth_value)
    assert json.loads(request.content) == _expected_request_body(provider, query, 3)


async def test_search_web_skips_rows_without_a_citable_http_url(
    search_tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    provider_http: RecordedProvider,
) -> None:
    """Fails when a URL-less, ``javascript:``, or unparsable row is returned or consumes a rank."""
    payload = _recorded("search_postgresql_release.json")
    payload["results"][0]["url"] = "https://[broken"
    provider_http.reply(200, payload)
    query = _unique_query("malformed source")

    result = _final_result(await _run_search_web(search_tenants[0], {"query": query, "limit": 5}))

    assert result["sources"] == _cited_sources(
        *_ranked(_RELEASE_NOTES_SOURCE, _VERSIONING_SOURCE, _ANNOUNCEMENT_SOURCE)
    )
    assert json.loads(provider_http.requests[0].content) == _expected_request_body("perplexity", query, 5)


@pytest.mark.parametrize("provider", _PROVIDERS)
@pytest.mark.parametrize(("recency", "days"), [("day", 1), ("week", 7), ("month", 30), ("year", 365)])
async def test_search_web_sends_recency_as_each_providers_published_after_date(
    search_tenants: tuple[str, str],
    configure_web_search: ConfigureWebSearch,
    provider_http: RecordedProvider,
    provider: str,
    recency: str,
    days: int,
) -> None:
    """Fails when a recency window is not converted to the UTC start date sent as the provider's published-after
    filter in its documented format and echoed in the result, or when a provider recency switch is sent instead."""
    await configure_web_search(search_tenants[0], (provider,))
    provider_http.reply(200, _recorded("search_postgresql_release.json", provider))
    query = _unique_query("PostgreSQL release news")

    result = _final_result(await _run_search_web(search_tenants[0], {"query": query, "recency": recency, "limit": 4}))

    published_after = datetime.now(UTC).date() - timedelta(days=days)
    assert (result["provider"], result["recency"], result["published_after"]) == (
        provider,
        recency,
        published_after.isoformat(),
    )
    assert json.loads(provider_http.requests[0].content) == _expected_request_body(provider, query, 4, published_after)


async def test_search_web_caches_by_tenant_query_limit_and_published_after_date(
    search_tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    provider_http: RecordedProvider,
) -> None:
    """Fails when a repeated search pays the provider again, or when a different limit or date filter is served
    from another search's cache entry."""
    tenant = search_tenants[0]
    query = _unique_query("latest PostgreSQL release")
    provider_http.reply(200, _recorded("search_postgresql_release.json"), times=3)

    default = _final_result(await _run_search_web(tenant, {"query": query}))
    repeat = _final_result(await _run_search_web(tenant, {"query": f"  {query.upper()} "}))
    wide = _final_result(await _run_search_web(tenant, {"query": query, "limit": 5}))
    recent = _final_result(await _run_search_web(tenant, {"query": query, "recency": "week"}))
    repeat_recent = _final_result(await _run_search_web(tenant, {"query": query, "recency": "week"}))

    assert repeat["sources"] == default["sources"]
    assert len(wide["sources"]) == 4
    assert repeat_recent == recent
    bodies = [json.loads(request.content) for request in provider_http.requests]
    assert [(body["max_results"], body.get("search_after_date_filter")) for body in bodies] == [
        (3, None),
        (5, None),
        (3, (datetime.now(UTC).date() - timedelta(days=7)).strftime("%m/%d/%Y")),
    ]


async def test_search_web_cache_never_serves_one_providers_response_for_another(
    search_tenants: tuple[str, str],
    configure_web_search: ConfigureWebSearch,
    provider_http: RecordedProvider,
) -> None:
    """Fails when switching the tenant's selected provider serves the previous provider's cached response, or when
    a repeat search on the newly selected provider pays again."""
    tenant = search_tenants[0]
    query = _unique_query("latest PostgreSQL release")
    await configure_web_search(tenant, ("perplexity", "exa"), selected="perplexity")
    provider_http.reply(200, _recorded("search_postgresql_release.json", "perplexity"))
    provider_http.reply(200, _recorded("search_postgresql_release.json", "exa"))

    from_perplexity = _final_result(await _run_search_web(tenant, {"query": query}))
    async with tenant_context(tenant):
        await set_tenant_web_search_provider("exa", updated_by=_USER_ID)
    from_exa = _final_result(await _run_search_web(tenant, {"query": query}))
    repeat_exa = _final_result(await _run_search_web(tenant, {"query": query}))

    assert (from_perplexity["provider"], from_exa["provider"]) == ("perplexity", "exa")
    assert from_exa["sources"] == repeat_exa["sources"] == _cited_sources(*_ranked(*_STANDARD_SOURCES["exa"][:3]))
    assert [str(request.url) for request in provider_http.requests] == [
        PERPLEXITY_SEARCH_ENDPOINT,
        EXA_SEARCH_ENDPOINT,
    ]


async def test_search_web_reports_no_results_when_the_provider_finds_nothing(
    search_tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    provider_http: RecordedProvider,
) -> None:
    """Fails when an empty provider result list is not reported with the no_results_found discriminator."""
    query = _unique_query("zqxv plorbnik vemmtrasq")
    provider_http.reply(200, _recorded("search_no_results.json"))

    result = _final_result(await _run_search_web(search_tenants[0], {"query": query}))

    assert result == _search_result(query, [], no_results_reason="no_results_found")


async def test_search_web_text_returns_the_standard_shape_without_cite_handles(
    search_tenants: tuple[str, str],
    configure_web_search: ConfigureWebSearch,
    provider_http: RecordedProvider,
) -> None:
    """Fails when the conversation-free helper drifts from the tool's result shape or ignores the tenant's
    provider selection."""
    tenant = search_tenants[0]
    await configure_web_search(tenant, ("perplexity", "parallel"), selected="parallel")
    query = _unique_query("PostgreSQL company profile")
    provider_http.reply(200, _recorded("search_postgresql_release.json", "parallel"))

    async with tenant_context(tenant):
        set_full_context_fixture(None, tenant, _USER_ID)
        try:
            result = await search_web_text(query=query, num_results=4)
        finally:
            clear_context()

    assert result == _search_result(query, _ranked(*_STANDARD_SOURCES["parallel"]), provider="parallel")
    assert json.loads(provider_http.requests[0].content) == _expected_request_body("parallel", query, 4)


@pytest.mark.parametrize("provider", _PROVIDERS)
@pytest.mark.parametrize(
    ("status", "body", "error_type", "message"),
    [
        (
            401,
            '{"error":"invalid api key"}',
            "CONFIGURATION_ERROR",
            'credentials were rejected: {"error":"invalid api key"}',
        ),
        (400, '{"error":"bad request"}', "VALIDATION_ERROR", 'rejected the search request: {"error":"bad request"}'),
    ],
)
async def test_search_web_maps_non_retried_provider_statuses_naming_the_provider(
    search_tenants: tuple[str, str],
    configure_web_search: ConfigureWebSearch,
    provider_http: RecordedProvider,
    provider: str,
    status: int,
    body: str,
    error_type: str,
    message: str,
) -> None:
    """Fails when 401 or 400 maps to another discriminator, is retried inside the tool, or names another
    provider."""
    await configure_web_search(search_tenants[0], (provider,))
    provider_http.reply(status, body)

    error = _error(await _run_search_web(search_tenants[0], {"query": _unique_query("latest PostgreSQL release")}))

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        error_type,
        False,
        f"{_DISPLAY_NAMES[provider]} {message}",
    )
    assert len(provider_http.requests) == 1


async def test_search_web_maps_a_parallel_422_to_a_rejected_request(
    search_tenants: tuple[str, str],
    configure_web_search: ConfigureWebSearch,
    provider_http: RecordedProvider,
) -> None:
    """Fails when Parallel's request-validation status is reported as a provider failure instead of a rejected
    request."""
    await configure_web_search(search_tenants[0], ("parallel",))
    provider_http.reply(422, '{"type":"error","error":{"ref_id":"r1","message":"invalid"}}')

    error = _error(await _run_search_web(search_tenants[0], {"query": _unique_query("latest PostgreSQL release")}))

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "VALIDATION_ERROR",
        False,
        'Parallel rejected the search request: {"type":"error","error":{"ref_id":"r1","message":"invalid"}}',
    )


async def test_search_web_waits_out_429s_then_reports_rate_limited(
    search_tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    provider_http: RecordedProvider,
) -> None:
    """Fails when a 429 is not retried after Retry-After up to the bound before surfacing as RATE_LIMITED."""
    provider_http.reply(429, '{"error":"rate limit"}', times=3, headers={"retry-after": "0"})

    error = _error(await _run_search_web(search_tenants[0], {"query": _unique_query("latest PostgreSQL release")}))

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "RATE_LIMITED",
        True,
        'Perplexity rate limit exceeded: {"error":"rate limit"}',
    )
    assert len(provider_http.requests) == 3


async def test_search_web_recovers_when_a_429_clears_within_the_retry_bound(
    search_tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    provider_http: RecordedProvider,
) -> None:
    """Fails when a single burst 429 reaches the model instead of being absorbed by the Retry-After wait."""
    provider_http.reply(429, '{"error":"rate limit"}', headers={"retry-after": "0"})
    provider_http.reply(200, _recorded("search_postgresql_release.json"))

    result = _final_result(
        await _run_search_web(search_tenants[0], {"query": _unique_query("latest PostgreSQL release")})
    )

    assert result["sources"] == _cited_sources(*_ranked(_HOMEPAGE_SOURCE, _RELEASE_NOTES_SOURCE, _VERSIONING_SOURCE))
    assert len(provider_http.requests) == 2


@pytest.mark.parametrize("provider", _PROVIDERS)
async def test_search_web_retries_a_503_once_then_reports_provider_error_naming_the_provider(
    search_tenants: tuple[str, str],
    configure_web_search: ConfigureWebSearch,
    provider_http: RecordedProvider,
    provider: str,
) -> None:
    """Fails when a transient 503 is not retried exactly once before surfacing as a retryable PROVIDER_ERROR that
    names the provider."""
    await configure_web_search(search_tenants[0], (provider,))
    provider_http.reply(503, "upstream unavailable", times=2)

    error = _error(await _run_search_web(search_tenants[0], {"query": _unique_query("latest PostgreSQL release")}))

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "PROVIDER_ERROR",
        True,
        f"{_DISPLAY_NAMES[provider]} API error: 503 - upstream unavailable",
    )
    assert len(provider_http.requests) == 2


async def test_search_web_recovers_when_the_retry_after_a_503_succeeds(
    search_tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    provider_http: RecordedProvider,
) -> None:
    """Fails when a single transient 503 reaches the model instead of being absorbed by the retry."""
    provider_http.reply(503, "upstream unavailable")
    provider_http.reply(200, _recorded("search_postgresql_release.json"))

    result = _final_result(
        await _run_search_web(search_tenants[0], {"query": _unique_query("latest PostgreSQL release")})
    )

    assert result["sources"] == _cited_sources(*_ranked(_HOMEPAGE_SOURCE, _RELEASE_NOTES_SOURCE, _VERSIONING_SOURCE))
    assert len(provider_http.requests) == 2


@pytest.mark.parametrize(
    ("provider", "body", "message"),
    [
        ("perplexity", _recorded("search_malformed_shape.json"), "Perplexity returned an unexpected response shape."),
        ("perplexity", {"results": ["not an object"]}, "Perplexity returned an unexpected response shape."),
        ("perplexity", '{"results":', "Perplexity returned malformed JSON."),
        ("exa", {"requestId": "r", "results": None}, "Exa returned an unexpected response shape."),
        (
            "exa",
            {"requestId": "r", "results": [{"url": _HOMEPAGE_URL, "highlights": "not a list"}]},
            "Exa returned an unexpected response shape.",
        ),
        ("exa", '{"results":', "Exa returned malformed JSON."),
        ("parallel", {"search_id": "s", "results": "none"}, "Parallel returned an unexpected response shape."),
        (
            "parallel",
            {"search_id": "s", "results": [{"url": _HOMEPAGE_URL, "excerpts": [1]}]},
            "Parallel returned an unexpected response shape.",
        ),
        ("parallel", '{"results":', "Parallel returned malformed JSON."),
    ],
)
async def test_search_web_fails_loudly_on_a_malformed_provider_body(
    search_tenants: tuple[str, str],
    configure_web_search: ConfigureWebSearch,
    provider_http: RecordedProvider,
    provider: str,
    body: dict[str, Any] | str,
    message: str,
) -> None:
    """Fails when a 200 body that breaks the provider contract is reported as an empty search."""
    await configure_web_search(search_tenants[0], (provider,))
    provider_http.reply(200, body)

    error = _error(await _run_search_web(search_tenants[0], {"query": _unique_query("latest PostgreSQL release")}))

    assert (error["error_type"], error["retryable"], error["error_message"]) == ("PROVIDER_ERROR", True, message)


@pytest.mark.parametrize(
    ("providers", "selected", "expected_provider"),
    [
        (("perplexity", "exa", "parallel"), "exa", "exa"),
        (("perplexity",), "perplexity", "perplexity"),
        (("parallel",), None, "parallel"),
        (("perplexity",), None, "perplexity"),
    ],
)
async def test_search_web_uses_the_selected_provider_else_the_only_configured_one(
    search_tenants: tuple[str, str],
    configure_web_search: ConfigureWebSearch,
    provider_http: RecordedProvider,
    providers: tuple[str, ...],
    selected: str | None,
    expected_provider: str,
) -> None:
    """Fails when the tenant's selected provider is not the one called, or when a tenant with exactly one configured
    provider and no selection does not search with it."""
    keys = await configure_web_search(search_tenants[1], providers, selected=selected)
    provider_http.reply(200, _recorded("search_postgresql_release.json", expected_provider))

    result = _final_result(
        await _run_search_web(search_tenants[1], {"query": _unique_query("latest PostgreSQL release")})
    )

    assert result["provider"] == expected_provider
    [request] = provider_http.requests
    auth_header, auth_value = _expected_auth_header(expected_provider, keys[expected_provider])
    assert (str(request.url), request.headers[auth_header]) == (_ENDPOINTS[expected_provider], auth_value)


@pytest.mark.parametrize(
    ("tenant_providers", "platform_providers", "default", "expected_provider"),
    [
        ((), ("exa",), None, "exa"),
        (("parallel",), ("perplexity", "exa"), None, "parallel"),
        (("parallel",), ("perplexity",), "perplexity", "parallel"),
        ((), ("perplexity", "exa"), "exa", "exa"),
    ],
)
async def test_search_web_prefers_a_tenant_key_then_the_deployment_default_then_the_only_platform_key(
    search_tenants: tuple[str, str],
    configure_web_search: ConfigureWebSearch,
    provider_http: RecordedProvider,
    monkeypatch: pytest.MonkeyPatch,
    tenant_providers: tuple[str, ...],
    platform_providers: tuple[str, ...],
    default: str | None,
    expected_provider: str,
) -> None:
    """Fails when platform keys outrank the tenant's own key, when the deployment default is ignored for a tenant
    without keys, or when a single platform key does not count as the configured provider."""
    keys = await configure_web_search(search_tenants[1], tenant_providers)
    for provider in platform_providers:
        monkeypatch.setenv(_PLATFORM_ENV_VARS[provider], f"{provider}-platform-key")
    await converge_platform_keys(search_tenants[1])
    monkeypatch.setattr(web_search_selection, "WEB_SEARCH_PROVIDER", default)
    provider_http.reply(200, _recorded("search_postgresql_release.json", expected_provider))

    result = _final_result(
        await _run_search_web(search_tenants[1], {"query": _unique_query("latest PostgreSQL release")})
    )

    assert result["provider"] == expected_provider
    auth_header, auth_value = _expected_auth_header(
        expected_provider, keys.get(expected_provider, f"{expected_provider}-platform-key")
    )
    assert provider_http.requests[0].headers[auth_header] == auth_value


@pytest.mark.parametrize(
    ("tenant_providers", "platform_providers", "selected", "default", "message", "details"),
    [
        (
            ("perplexity", "exa"),
            (),
            "parallel",
            None,
            "Parallel is this tenant's selected web search provider but has no key - an admin can add its key in "
            "Integrations settings.",
            {"integration_id": "parallel", "integration_display_name": "Parallel"},
        ),
        (
            (),
            (),
            None,
            None,
            "No web search provider key is configured for this tenant - an admin can add one in Integrations settings.",
            {"capability": "web_search"},
        ),
        (
            ("perplexity", "exa"),
            ("parallel",),
            None,
            "parallel",
            "Several web search providers have keys in this tenant (Perplexity, Exa) - an admin must choose the "
            "tenant's web search provider.",
            {"capability": "web_search"},
        ),
        (
            (),
            ("perplexity", "exa"),
            None,
            None,
            "This deployment supplies keys for several web search providers (Perplexity, Exa) - an admin must choose "
            "the tenant's web search provider, or the operator must set WEB_SEARCH_PROVIDER.",
            {"capability": "web_search"},
        ),
        (
            (),
            ("perplexity", "exa"),
            None,
            "parallel",
            "Parallel is this deployment's default web search provider but the deployment has no key for it - an "
            "admin can add its key in Integrations settings.",
            {"integration_id": "parallel", "integration_display_name": "Parallel"},
        ),
        (
            (),
            ("perplexity",),
            None,
            "tavily",
            "This deployment's WEB_SEARCH_PROVIDER is 'tavily', which is not a web search integration "
            "(exa, parallel, perplexity) - the operator must correct it.",
            {"capability": "web_search"},
        ),
    ],
)
async def test_search_web_reports_an_unresolvable_provider_as_a_configuration_error(
    search_tenants: tuple[str, str],
    configure_web_search: ConfigureWebSearch,
    provider_http: RecordedProvider,
    monkeypatch: pytest.MonkeyPatch,
    tenant_providers: tuple[str, ...],
    platform_providers: tuple[str, ...],
    selected: str | None,
    default: str | None,
    message: str,
    details: dict[str, str],
) -> None:
    """Fails when a selected or default provider without a key falls over to another provider, when no or several
    candidate providers reach any provider or produce a retryable error, or when the error does not name the
    integration (or, when any web search integration would do, the capability) an admin must set up."""
    await configure_web_search(search_tenants[1], tenant_providers, selected=selected)
    for provider in platform_providers:
        monkeypatch.setenv(_PLATFORM_ENV_VARS[provider], f"{provider}-platform-key")
    await converge_platform_keys(search_tenants[1])
    monkeypatch.setattr(web_search_selection, "WEB_SEARCH_PROVIDER", default)

    error = _error(await _run_search_web(search_tenants[1], {"query": _unique_query("latest PostgreSQL release")}))

    assert (error["error_type"], error["retryable"], error["error_message"]) == ("CONFIGURATION_ERROR", False, message)
    assert error["error_info"]["details"] == details
    assert error["error_info"]["tool_display_name"] == "Search Web"
    assert error["error_category"] == "tool_configuration"
    assert provider_http.requests == []


@pytest.mark.parametrize(
    "arguments",
    [
        {"query": "x" * 1001},
        {"query": "   "},
        {"query": "latest PostgreSQL release", "limit": 11},
        {"query": "latest PostgreSQL release", "recency": "fortnight"},
    ],
)
async def test_search_web_rejects_invalid_arguments_before_calling_the_provider(
    search_tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    provider_http: RecordedProvider,
    arguments: dict[str, Any],
) -> None:
    """Fails when an over-long, blank, out-of-range, or unknown-recency argument reaches the paid provider."""
    error = _error(await _run_search_web(search_tenants[0], arguments))

    assert (error["error_type"], error["retryable"]) == ("ToolValidationError", False)
    assert provider_http.requests == []


async def test_search_web_dedupes_identical_concurrent_queries_within_one_tenant_only(
    search_tenants: tuple[str, str],
    tenant_keys: dict[str, str],
    provider_http: RecordedProvider,
) -> None:
    """Fails when identical concurrent searches pay twice, or when one tenant's response is reused for another."""
    tenant_a, tenant_b = search_tenants
    query = _unique_query("latest PostgreSQL release")
    provider_http.gate = asyncio.Event()
    provider_http.reply(200, _recorded("search_postgresql_release.json"), times=2)

    def start(tenant: str) -> Awaitable[list[Event]]:
        return asyncio.create_task(_run_search_web(tenant, {"query": query}))

    first_a = start(tenant_a)
    await provider_http.wait_for_requests(1)
    second_a = start(tenant_a)
    only_b = start(tenant_b)
    await provider_http.wait_for_requests(2)
    provider_http.gate.set()
    results = [_final_result(events) for events in await asyncio.gather(first_a, second_a, only_b)]

    assert results[0] == results[1] == results[2]
    assert sorted(request.headers["Authorization"] for request in provider_http.requests) == sorted(
        [f"Bearer {tenant_keys[tenant_a]}", f"Bearer {tenant_keys[tenant_b]}"]
    )


@pytest.mark.real_api
async def test_search_web_live_perplexity_returns_resolvable_citations(search_tenants: tuple[str, str]) -> None:
    """Fails when the live Perplexity Search API response no longer projects into the cited-source contract."""
    if not _LIVE_PERPLEXITY_KEY:
        pytest.fail("The real_api search_web case requires PERPLEXITY_API_KEY")
    tenant = search_tenants[0]
    await store_workspace_key(tenant, "perplexity", {"api_key": _LIVE_PERPLEXITY_KEY})
    try:
        query = f"What is the latest stable release of PostgreSQL? ({uuid.uuid4().hex[:6]})"
        result = _final_result(await _run_search_web(tenant, {"query": query, "limit": 3}))
    finally:
        await delete_workspace_key(tenant, "perplexity")

    assert result == _search_result(query, result["sources"])
    assert 1 <= len(result["sources"]) <= 3
    assert [source["index"] for source in result["sources"]] == list(range(1, len(result["sources"]) + 1))
    for source in result["sources"]:
        assert source["citation"]["type"] == "web"
        assert source["citation"]["url"].startswith(("https://", "http://"))


_SIBLING_HEDGE = re.compile(r"When you have them: (?P<hedged>[^.]*)\.")


@pytest.mark.parametrize(
    "agent_name", ["MainAgent", "ResearchAgent", "DefaultSubAgent", "ResourceAuthorAgent", "ModelCouncilAgent"]
)
async def test_search_web_definition_names_unhedged_only_siblings_the_agent_is_offered(
    search_tenants: tuple[str, str], tenant_keys: dict[str, str], agent_name: str
) -> None:
    """Fails when an agent offered search_web (the tenant has a web search key) reads a sibling tool name outside
    the 'When you have them' clause that the same agent is not offered."""
    async with tenant_context(search_tenants[0]):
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


@pytest.mark.parametrize(
    ("providers", "offered"),
    [(("perplexity",), True), (("exa",), True), (("parallel",), True), (("exa", "parallel"), True), ((), False)],
)
async def test_search_web_is_offered_when_any_web_search_provider_is_configured(
    search_tenants: tuple[str, str],
    configure_web_search: ConfigureWebSearch,
    providers: tuple[str, ...],
    offered: bool,
) -> None:
    """Fails when search_web is hidden from an agent while some web search provider is configured for the tenant,
    or offered when none is."""
    await configure_web_search(search_tenants[1], providers)

    token = current_request_cache.set({})
    try:
        async with tenant_context(search_tenants[1]):
            registry = DatabaseBackedRegistry(cache_enabled=False)
            agent = await registry.get_agent_by_name("ResearchAgent", use_cache=False)
    finally:
        current_request_cache.reset(token)

    assert agent is not None
    assert ("search_web" in {definition["function"]["name"] for definition in agent.tool_definitions}) is offered
