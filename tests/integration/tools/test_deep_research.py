"""Integration contract for ``deep_research`` executed through ``Tool.run``.

Each case runs against real, freshly provisioned and bootstrapped tenant databases; the first tenant stores a
Perplexity key through ``TenantExternalApiKeyService`` and the second has none. Perplexity is replayed at the HTTP
transport layer: an ``httpx.MockTransport`` backs the pooled Perplexity client and answers every search with one
recorded body from ``tests/fixtures/perplexity``. The query-generation, gap-analysis, and synthesis phases call the
real LLM, so every case that reaches them is marked ``real_api`` and needs ``OPENAI_API_KEY``.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Callable
import json
import os
from pathlib import Path
import re
from typing import Any
import uuid

import httpx
import pytest
import pytest_asyncio

from config.settings import DEFAULT_AGENT_LLM_MODEL
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.context.tool_context import set_tenant_context
from framework.database.connection import _tenant_database_registry, get_database, tenant_context
from framework.database.tenant_provisioning import TenantProvisioner
from framework.integrations.perplexity import PERPLEXITY_INTEGRATION_ID
from framework.llm.litellm_service import LiteLLMService
from framework.models.executable import Event, EventType
from framework.services import ServiceRegistry
from framework.services.tenant_external_api_key_service import get_tenant_external_api_key_service
from framework.tools.runtime_context import build_tool_runtime_context
from framework.utils.encryption import get_encryption_service
from tests.fixtures.principals import canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory
from tools.research import search_web as search_web_module
from tools.research.deep_research import deep_research

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio(loop_scope="module")]

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "perplexity"
_TENANT_PREFIX = "processing-test-deep-research-"
_USER_ID = canonical_test_user_id("deep-research-integration")
_TEST_ENCRYPTION_KEY = "5f" * 32
_RESULT_KEYS = {
    "type",
    "summary",
    "sources",
    "confidence_score",
    "iterations_used",
    "search_queries_tried",
    "completion_reason",
}
_SOURCE_KEYS = {"n", "title", "url", "date", "snippet", "query"}
_CITATION_MARKER_RE = re.compile(r"\[(\d+)\]")


def _recorded(name: str) -> dict[str, Any]:
    return json.loads((_FIXTURES / name).read_text())


class RecordedPerplexity:
    """Answer every search with one recorded response and record the requests the tool sends."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self._response: Callable[[], httpx.Response] | None = None

    def always(self, status: int, body: dict[str, Any] | str) -> None:
        if isinstance(body, str):
            self._response = lambda: httpx.Response(status, text=body)
        else:
            self._response = lambda: httpx.Response(status, json=body)

    def searched_queries(self) -> list[str]:
        return [json.loads(request.content)["messages"][1]["content"] for request in self.requests]

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self._response is None:
            raise AssertionError(f"Unexpected Perplexity request #{len(self.requests)}")
        return self._response()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def tenants() -> AsyncIterator[tuple[str, str]]:
    """Provision, migrate, and bootstrap two disposable tenant databases."""
    if not os.getenv("DATABASE_URL"):
        pytest.fail("deep_research integration tests require DATABASE_URL for disposable tenant databases")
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
                result = await bootstrap_tenant(await get_database())
            assert result.errors == []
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


@pytest.fixture
def llm_service() -> Any:
    """Register the real LiteLLM service the research phases resolve from the service registry."""
    if not os.getenv("OPENAI_API_KEY"):
        pytest.fail("deep_research real_api cases require OPENAI_API_KEY")
    previous = ServiceRegistry.all().get("llm_service")
    ServiceRegistry.register("llm_service", LiteLLMService(default_model=DEFAULT_AGENT_LLM_MODEL))
    yield
    if previous is None:
        ServiceRegistry.all().pop("llm_service", None)
    else:
        ServiceRegistry.register("llm_service", previous)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def keyed_tenant(tenants: tuple[str, str]) -> AsyncIterator[str]:
    tenant = tenants[0]
    service = get_tenant_external_api_key_service()
    await service.save_integration_credentials(
        tenant_id=tenant,
        integration_id=PERPLEXITY_INTEGRATION_ID,
        credentials={"api_key": f"pplx-test-{uuid.uuid4().hex}"},
        user_id=_USER_ID,
    )
    yield tenant
    await service.delete_integration(tenant_id=tenant, integration_id=PERPLEXITY_INTEGRATION_ID, user_id=_USER_ID)


@pytest_asyncio.fixture(loop_scope="module")
async def perplexity() -> AsyncIterator[RecordedPerplexity]:
    recorded = RecordedPerplexity()
    loop = asyncio.get_running_loop()
    previous = search_web_module._http_clients_by_loop.get(loop)
    client = httpx.AsyncClient(transport=httpx.MockTransport(recorded.handle))
    search_web_module._http_clients_by_loop[loop] = client
    search_web_module._search_response_cache.clear()
    try:
        yield recorded
    finally:
        await client.aclose()
        search_web_module._search_response_cache.clear()
        if previous is None:
            search_web_module._http_clients_by_loop.pop(loop, None)
        else:
            search_web_module._http_clients_by_loop[loop] = previous


async def _run_deep_research(tenant: str, arguments: dict[str, Any]) -> list[Event]:
    """Run the tool inside the tenant scope a chat request establishes for tool execution."""
    set_tenant_context(tenant)
    async with tenant_context(tenant):
        runtime = build_tool_runtime_context(
            call_id=RealTestDataFactory.create_unique_id("deep-research-call"),
            tenant_id=tenant,
            user_id=_USER_ID,
            agent_id="ResearchAgent",
        )
        return [event async for event in deep_research.get().run(arguments, runtime=runtime)]


def _final_result(events: list[Event]) -> dict[str, Any]:
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert errors == []
    results = [
        event.content
        for event in events
        if event.type == EventType.DELTA
        and isinstance(event.content, dict)
        and event.content.get("type") == "deep_research_result"
    ]
    assert len(results) == 1
    return results[0]


def _progress(events: list[Event]) -> list[dict[str, Any]]:
    progress: list[dict[str, Any]] = []
    for event in events:
        if event.type != EventType.DELTA:
            continue
        content = event.content.model_dump() if hasattr(event.content, "model_dump") else event.content
        if isinstance(content, dict) and content.get("type") == "tool_progress":
            progress.append(content)
    return progress


def _error(events: list[Event]) -> dict[str, Any]:
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert len(errors) == 1
    return errors[0]


@pytest.mark.real_api
async def test_deep_research_returns_a_report_whose_markers_index_its_sources(
    keyed_tenant: str,
    llm_service: None,
    perplexity: RecordedPerplexity,
) -> None:
    """Fails when the payload shape drifts, sources come back empty, or a summary [n] marker has no source."""
    recorded = _recorded("sonar_postgresql_release.json")
    perplexity.always(200, recorded)

    events = await _run_deep_research(
        keyed_tenant,
        {
            "query": "What is the latest stable PostgreSQL release, and where is it announced?",
            "max_iterations": 1,
            "sources_per_query": 1,
        },
    )
    result = _final_result(events)

    assert set(result) == _RESULT_KEYS
    assert result["type"] == "deep_research_result"
    assert result["iterations_used"] == 1
    assert result["completion_reason"] in {"quality_threshold_met", "max_iterations_reached"}
    sources = result["sources"]
    assert len(sources) >= 1
    assert [source["n"] for source in sources] == list(range(1, len(sources) + 1))
    recorded_urls = {row["url"] for row in recorded["search_results"] if "url" in row}
    for source in sources:
        assert set(source) == _SOURCE_KEYS
        assert source["url"].startswith("https://")
        assert source["url"] in recorded_urls
    markers = [int(marker) for marker in _CITATION_MARKER_RE.findall(result["summary"])]
    assert markers
    assert all(1 <= marker <= len(sources) for marker in markers)

    tried = result["search_queries_tried"]
    assert 1 <= len(tried) <= 3
    assert len({query.casefold() for query in tried}) == len(tried)
    assert sorted(perplexity.searched_queries()) == sorted(tried)

    phases = [update["phase"] for update in _progress(events)]
    assert phases[0] == "starting"
    assert phases[-2:] == ["synthesizing", "complete"]
    assert isinstance(_progress(events)[-1]["knowledge_gaps_identified"], list)


@pytest.mark.real_api
async def test_deep_research_retries_then_surfaces_rate_limiting_when_every_search_is_throttled(
    keyed_tenant: str,
    llm_service: None,
    perplexity: RecordedPerplexity,
) -> None:
    """Fails when an all-429 round is swallowed into a report, not retried once, or loses its discriminator."""
    perplexity.always(429, '{"error":"rate limit"}')

    error = _error(
        await _run_deep_research(keyed_tenant, {"query": "Compare pgvector and Qdrant licensing", "max_iterations": 1})
    )

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "RATE_LIMITED",
        True,
        'Perplexity rate limit exceeded: {"error":"rate limit"}',
    )
    attempts = Counter(perplexity.searched_queries())
    assert 1 <= len(attempts) <= 3
    assert set(attempts.values()) == {2}


@pytest.mark.real_api
async def test_deep_research_without_a_tenant_key_is_a_configuration_error(
    tenants: tuple[str, str],
    llm_service: None,
    perplexity: RecordedPerplexity,
) -> None:
    """Fails when a tenant without a Perplexity key gets a report or a retryable error instead of the key error."""
    error = _error(
        await _run_deep_research(tenants[1], {"query": "Compare pgvector and Qdrant licensing", "max_iterations": 1})
    )

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "CONFIGURATION_ERROR",
        False,
        "Perplexity key not configured for this tenant - an admin can add it under LLM config / external keys.",
    )
    assert perplexity.requests == []


@pytest.mark.real_api
async def test_deep_research_with_no_search_results_fails_with_no_results(
    keyed_tenant: str,
    llm_service: None,
    perplexity: RecordedPerplexity,
) -> None:
    """Fails when a run that found no citable source synthesizes a report from model memory."""
    perplexity.always(200, _recorded("sonar_no_results.json"))

    events = await _run_deep_research(
        keyed_tenant, {"query": "zqxv plorbnik vemmtrasq market overview", "max_iterations": 1}
    )
    error = _error(events)

    assert (error["error_type"], error["retryable"]) == ("NO_RESULTS", False)
    assert perplexity.requests
    assert "synthesizing" not in [update["phase"] for update in _progress(events)]


@pytest.mark.parametrize(
    "arguments",
    [
        {"query": "x" * 2001},
        {"query": "   "},
        {"query": "Compare pgvector and Qdrant", "max_iterations": 6},
        {"query": "Compare pgvector and Qdrant", "sources_per_query": 0},
        {"query": "Compare pgvector and Qdrant", "sources_per_iteration": 2},
    ],
)
async def test_deep_research_rejects_invalid_arguments_before_any_provider_call(
    keyed_tenant: str,
    perplexity: RecordedPerplexity,
    arguments: dict[str, Any],
) -> None:
    """Fails when an over-long, blank, out-of-range, or retired argument reaches the LLM or paid search."""
    error = _error(await _run_deep_research(keyed_tenant, arguments))

    assert (error["error_type"], error["retryable"]) == ("ToolValidationError", False)
    assert perplexity.requests == []
