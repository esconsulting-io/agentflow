"""Integration contract for the ``save_memory`` tool executed through ``Tool.run``.

Every case runs on its own freshly provisioned, migrated and bootstrapped tenant database with real
PostgreSQL/pgvector, the real Redis budget admission pool, and the production settings, memory service, dedup and
error-classification code. Embeddings are the only external service, replaced at its transport boundary: LiteLLM's
OpenAI client sends its requests through ``litellm.aclient_session``, an ``httpx.AsyncClient`` backed by
``DeterministicEmbeddingProvider``, which answers with a deterministic bag-of-words vector so restatements of one
fact are near-identical and different facts are not.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
import re
import threading
from typing import Any
import uuid

import httpx
import litellm
import pytest
import pytest_asyncio
import sqlalchemy as sa

from config import settings as config
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.budget.funder_runtime import close_funder_runtime, runtime_authority, start_funder_runtime
from framework.budget.identity import TenantShardIdentity
from framework.budget.user_reconciliation import reconcile_users
from framework.context.tool_context import clear_context
from framework.database.base import CORE_MEMORY_PROMPT_MAX_CHARS
from framework.database.connection import (
    _tenant_database_registry,
    get_async_session,
    get_database,
    tenant_context,
)
from framework.database.tenant_provisioning import TenantProvisioner
from framework.memory.embedding import MEMORY_EMBEDDING_DIM, MEMORY_EMBEDDING_MODEL
from framework.models.executable import Event, EventType
from framework.services.settings_service import SettingsPatch, SettingsService
from framework.tools.result_serialization import tool_result_to_jsonable
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.utils.real_data_factory import RealTestDataFactory
from tools.memory.memory_tools import recall_memory, save_memory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio(loop_scope="module"),
]

_TENANT_PREFIX = "processing-test-save-memory-"
_PROVIDER_KEY = "sk-savememorytest012"
# The autouse clean_test_environment fixture clears REDIS_URL for each test; restarting the admission pool inside a
# test restores the URL the module-scoped pool was opened with.
_REDIS_URL = os.environ.get("REDIS_URL")
_UUID_PATTERN = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


class DeterministicEmbeddingProvider:
    """OpenAI-compatible embeddings endpoint serving deterministic bag-of-words vectors.

    One hashed axis per non-stopword plus a constant axis, so texts with the same content words (in any order, any
    repetition count) have cosine similarity 1.0, and texts with different content words fall well below the archival
    dedup threshold.
    """

    STOPWORDS = frozenset({"a", "an", "the", "on", "our", "is", "of"})

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    @classmethod
    def vector(cls, text: str, dimensions: int) -> list[float]:
        values = [0.0] * dimensions
        values[0] = 0.1
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            if word not in cls.STOPWORDS:
                values[1 + int(hashlib.sha256(word.encode()).hexdigest(), 16) % (dimensions - 1)] += 1.0
        norm = math.sqrt(sum(value * value for value in values))
        return [value / norm for value in values]

    async def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
        dimensions = body["dimensions"]
        return httpx.Response(
            200,
            json={
                "object": "list",
                "model": body["model"],
                "data": [
                    {"object": "embedding", "index": index, "embedding": self.vector(text, dimensions)}
                    for index, text in enumerate(inputs)
                ],
                "usage": {"prompt_tokens": 8 * len(inputs), "total_tokens": 8 * len(inputs)},
            },
        )


class UnavailableEmbeddingProvider:
    """A real local HTTP server that answers every embeddings request with 503, recording each request it receives.

    It sits behind real sockets, so every attempt any client layer (LiteLLM, the OpenAI SDK, httpx) makes is counted.
    """

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                provider.requests.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
                body = json.dumps({"error": {"message": "provider unavailable", "type": "server_error"}}).encode()
                self.send_response(503)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                return None

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


@contextlib.asynccontextmanager
async def _unavailable_provider() -> AsyncIterator[UnavailableEmbeddingProvider]:
    """Route the OpenAI provider to a local server that is down (503) over a real network client."""
    stub = UnavailableEmbeddingProvider()
    stub.start()
    previous = litellm.aclient_session
    client = httpx.AsyncClient()
    litellm.aclient_session = client
    litellm.in_memory_llm_clients_cache.flush_cache()
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("OPENAI_BASE_URL", stub.base_url)
            yield stub
    finally:
        litellm.aclient_session = previous
        litellm.in_memory_llm_clients_cache.flush_cache()
        await client.aclose()
        stub.stop()


@dataclass(frozen=True)
class Tenant:
    name: str
    user_id: str
    provider: DeterministicEmbeddingProvider


@pytest.fixture(scope="module", autouse=True)
def _provider_environment() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("OPENAI_API_KEY", _PROVIDER_KEY)
        yield


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def budget_runtime() -> AsyncIterator[None]:
    """The process-owned Redis admission pool every provider attempt is admitted through."""
    await start_funder_runtime()
    try:
        yield
    finally:
        await close_funder_runtime()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def provider() -> AsyncIterator[DeterministicEmbeddingProvider]:
    embedding_provider = DeterministicEmbeddingProvider()
    previous = litellm.aclient_session
    client = httpx.AsyncClient(transport=httpx.MockTransport(embedding_provider.handle))
    litellm.aclient_session = client
    litellm.in_memory_llm_clients_cache.flush_cache()
    try:
        yield embedding_provider
    finally:
        litellm.aclient_session = previous
        litellm.in_memory_llm_clients_cache.flush_cache()
        await client.aclose()


@pytest_asyncio.fixture(loop_scope="module")
async def tenant(provider: DeterministicEmbeddingProvider, budget_runtime: None) -> AsyncIterator[Tenant]:
    """A disposable tenant database for one test: provisioned, migrated, bootstrapped, then dropped."""
    if not os.getenv("DATABASE_URL"):
        pytest.fail("save_memory integration tests require DATABASE_URL for a disposable tenant database")
    provisioner = TenantProvisioner()
    name = f"{_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    if not await provisioner.create_database(name):
        raise RuntimeError(f"Disposable tenant database already exists: {name}")
    try:
        await provisioner.run_migrations(name)
        async with tenant_context(name):
            result = await bootstrap_tenant(await get_database())
            assert result.errors == []
            shard = TenantShardIdentity.from_tenant_database(
                environment=config.settings.ENVIRONMENT, tenant_database=name
            )
            period = datetime.now(timezone.utc).date().replace(day=1)
            assert await reconcile_users(
                get_async_session, runtime_authority(), tenant_id=name, shard=shard, period_start=period
            )
        provider.requests.clear()
        yield Tenant(
            name=name,
            user_id=canonical_test_user_id(RealTestDataFactory.create_unique_id("save-memory-user")),
            provider=provider,
        )
    finally:
        clear_context()
        entry = _tenant_database_registry.detach_for_testing(name)
        if entry is not None:
            await entry.close()
        await provisioner.deprovision_tenant(name, force=True, deprovision_s3_bucket=False)


async def _run(
    tenant: Tenant,
    tool: Any,
    arguments: dict[str, Any],
    *,
    agent_id: str | None = None,
    conversation_id: str = "conv-save-memory",
) -> list[Event]:
    async with tenant_context(tenant.name):
        set_full_context_fixture(bearer_token=None, tenant_id=tenant.name, user_id=tenant.user_id, agent_id=agent_id)
        try:
            runtime = build_tool_runtime_context(
                call_id=RealTestDataFactory.create_unique_id("save-memory-call"),
                tenant_id=tenant.name,
                user_id=tenant.user_id,
                agent_id=agent_id,
                conversation_id=conversation_id,
            )
            return [event async for event in tool.get().run(arguments, runtime=runtime)]
        finally:
            clear_context()


def _result(events: list[Event]) -> Any:
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert errors == []
    [end] = [event for event in events if event.type == EventType.END]
    result = tool_result_to_jsonable(end.content)
    return result["result"] if isinstance(result, dict) and "result" in result else result


def _error(events: list[Event]) -> dict[str, Any]:
    assert [event for event in events if event.type == EventType.END] == []
    [error] = [event.content for event in events if event.type == EventType.ERROR]
    return tool_result_to_jsonable(error)


async def _rows(tenant: Tenant) -> list[dict[str, Any]]:
    async with tenant_context(tenant.name):
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text(
                    "SELECT id::text AS id, owner_user_id, scope, agent_id, kind, content, source_conversation_id, "
                    "content_embedding_model, vector_dims(content_embedding) AS embedding_dims, "
                    "content_embedding::text AS embedding FROM memories WHERE deleted_at IS NULL ORDER BY created_at"
                )
            )
            return [dict(row) for row in result.mappings().all()]


def _saved_id(result: str, prefix: str) -> str:
    match = re.fullmatch(rf"{re.escape(prefix)} id=({_UUID_PATTERN})", result)
    assert match is not None, result
    return match.group(1)


async def test_core_save_persists_one_user_row(tenant: Tenant) -> None:
    """Fails when a core save does not persist exactly the reported row for the runtime user and conversation."""
    result = _result(await _run(tenant, save_memory, {"content": "User prefers metric units."}))

    memory_id = _saved_id(result, "Memory saved.")
    assert await _rows(tenant) == [
        {
            "id": memory_id,
            "owner_user_id": tenant.user_id,
            "scope": "user",
            "agent_id": None,
            "kind": "core",
            "content": "User prefers metric units.",
            "source_conversation_id": "conv-save-memory",
            "content_embedding_model": None,
            "embedding_dims": None,
            "embedding": None,
        }
    ]
    assert tenant.provider.requests == []


async def test_archival_save_stores_the_pinned_model_embedding(tenant: Tenant) -> None:
    """Fails when an archival save does not store the provider's vector for the pinned memory model and width."""
    content = "Project BLUEHERON launches in March."
    result = _result(await _run(tenant, save_memory, {"content": content, "kind": "archival"}))

    memory_id = _saved_id(result, "Memory saved.")
    [row] = await _rows(tenant)
    assert (row["id"], row["kind"], row["content"]) == (memory_id, "archival", content)
    assert row["content_embedding_model"] == MEMORY_EMBEDDING_MODEL
    assert row["embedding_dims"] == MEMORY_EMBEDDING_DIM
    stored = json.loads(row["embedding"])
    expected = DeterministicEmbeddingProvider.vector(content, MEMORY_EMBEDDING_DIM)
    assert max(abs(a - b) for a, b in zip(stored, expected, strict=True)) < 1e-6
    [request] = tenant.provider.requests
    assert request["model"] == MEMORY_EMBEDDING_MODEL.split("/", 1)[-1]
    assert (request["input"], request["dimensions"]) == ([content], MEMORY_EMBEDDING_DIM)


async def test_identical_core_text_twice_reports_already_saved(tenant: Tenant) -> None:
    """Fails when an identical core save inserts a second row or reports itself as a new memory."""
    arguments = {"content": "User's name is Dana."}
    first = _saved_id(_result(await _run(tenant, save_memory, arguments)), "Memory saved.")
    second = _result(await _run(tenant, save_memory, arguments, conversation_id="conv-second"))

    assert second == f"Memory already saved. id={first}"
    [row] = await _rows(tenant)
    assert (row["id"], row["source_conversation_id"]) == (first, "conv-second")


async def test_archival_near_duplicate_reports_the_replaced_text(tenant: Tenant) -> None:
    """Fails when an archival restatement inserts a new row, or its result omits the text it overwrote."""
    original = "Acme renewal closes September 30."
    restated = "The Acme renewal closes on September 30."
    first = _saved_id(
        _result(await _run(tenant, save_memory, {"content": original, "kind": "archival"})), "Memory saved."
    )
    second = _result(await _run(tenant, save_memory, {"content": restated, "kind": "archival"}))

    assert second == f"Memory updated. id={first} previous={original}"
    [row] = await _rows(tenant)
    assert (row["id"], row["content"]) == (first, restated)

    long_original = "Globex contract owner Priya signs renewals. " * 10
    long_id = _saved_id(
        _result(await _run(tenant, save_memory, {"content": long_original, "kind": "archival"})), "Memory saved."
    )
    replaced = _result(
        await _run(tenant, save_memory, {"content": "Globex contract owner Priya signs renewals.", "kind": "archival"})
    )
    assert replaced == f"Memory updated. id={long_id} previous={long_original[:300]}"


async def test_agent_scope_stores_the_runtime_agent(tenant: Tenant) -> None:
    """Fails when scope='agent' is stored without the runtime agent, or as a user-scope row."""
    agent_id = RealTestDataFactory.create_unique_id("save-memory-agent")
    result = _result(
        await _run(tenant, save_memory, {"content": "Answer in bullet points.", "scope": "agent"}, agent_id=agent_id)
    )

    memory_id = _saved_id(result, "Memory saved.")
    [row] = await _rows(tenant)
    assert (row["id"], row["scope"], row["agent_id"], row["kind"]) == (memory_id, "agent", agent_id, "core")


async def test_disabled_memory_rejects_without_writing(tenant: Tenant) -> None:
    """Fails when save_memory writes a row while the user has turned memory off, or hides that reason."""
    async with tenant_context(tenant.name):
        await SettingsService().update_user_settings(
            tenant.user_id, SettingsPatch.model_validate({"capabilities": {"memoryEnabled": False}})
        )

    error = _error(await _run(tenant, save_memory, {"content": "User prefers tea."}))

    assert (error["error_message"], error["retryable"]) == ("Memory is turned off in settings.", False)
    assert await _rows(tenant) == []


async def test_full_core_budget_rejects_with_the_budget_error(tenant: Tenant) -> None:
    """Fails when a core save past the per-scope budget is written, or rejected without the actionable reason."""
    filler = CORE_MEMORY_PROMPT_MAX_CHARS // 5
    for index in range(4):
        _result(await _run(tenant, save_memory, {"content": f"{index}" + "x" * (filler - 1)}))

    error = _error(await _run(tenant, save_memory, {"content": "y" * filler}))

    assert error["error_message"] == (
        f"Memory rejected: user core memory budget of {CORE_MEMORY_PROMPT_MAX_CHARS} characters would be exceeded; "
        "delete or move an existing core memory to archival before adding this memory."
    )
    assert error["retryable"] is False
    assert len(await _rows(tenant)) == 4


async def test_unavailable_budget_authority_surfaces_the_typed_error(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an archival save whose embedding cannot be admitted reports anything but the typed, non-retryable
    budget error (for example the TypeError that masked it), or writes a row."""
    await close_funder_runtime()
    try:
        error = _error(await _run(tenant, save_memory, {"content": "Codename is BLUEHERON.", "kind": "archival"}))
    finally:
        monkeypatch.setattr(config, "REDIS_URL", _REDIS_URL)
        await start_funder_runtime()
        runtime_authority()

    assert {key: error[key] for key in ("error_type", "error_message", "error_category", "retryable")} == {
        "error_type": "BudgetEnforcementUnavailable",
        "error_message": "Redis admission pool is not ready; provider dispatch is disabled",
        "error_category": "budget_enforcement",
        "retryable": False,
    }
    assert error["error_info"] == {
        "tool_name": "save_memory",
        "inputs": {"content": "Codename is BLUEHERON.", "kind": "archival"},
    }
    assert tenant.provider.requests == []
    assert await _rows(tenant) == []


async def test_database_error_is_reported_without_sql(tenant: Tenant) -> None:
    """Fails when a database failure puts driver or SQL text in the model-facing error, or is marked retryable."""
    error = _error(await _run(tenant, save_memory, {"content": "User likes jazz."}, conversation_id="c" * 300))

    assert error["error_message"] == (
        "Memory could not be saved because of a database error; do not retry in this turn."
    )
    assert error["retryable"] is False
    assert "INSERT" not in json.dumps(error)
    assert await _rows(tenant) == []


async def test_rows_written_before_the_result_change_are_recalled(tenant: Tenant) -> None:
    """Fails when memories stored by the previous save_memory (whose result was 'Memory saved. id=...') stop being
    readable through recall_memory."""
    async with tenant_context(tenant.name):
        db = await get_database()
        async with db.async_session_factory() as session:
            memory_id = (
                await session.execute(
                    sa.text(
                        "INSERT INTO memories (owner_user_id, scope, kind, content, source_conversation_id, "
                        "created_at, updated_at) VALUES (:user_id, 'user', 'core', 'User works in Lisbon.', "
                        "'conv-before', now(), now()) RETURNING id::text"
                    ),
                    {"user_id": tenant.user_id},
                )
            ).scalar_one()
            await session.commit()

    recalled = json.loads(_result(await _run(tenant, recall_memory, {"query": ""})))

    assert recalled == [
        {"number": 1, "id": memory_id, "content": "User works in Lisbon.", "kind": "core", "scope": "user"}
    ]


async def test_archival_save_makes_one_provider_attempt_when_the_provider_is_down(tenant: Tenant) -> None:
    """Fails when an archival save whose embedding provider answers 503 retries the provider (more than one request
    reaches it), reports success, or writes a row."""
    content = "Codename is BLUEHERON."
    async with _unavailable_provider() as stub:
        error = _error(await _run(tenant, save_memory, {"content": content, "kind": "archival"}))

    assert len(stub.requests) == 1
    [request] = stub.requests
    assert (request["input"], request["dimensions"]) == ([content], MEMORY_EMBEDDING_DIM)
    assert error["error_type"] == "ServiceUnavailableError"
    assert tenant.provider.requests == []
    assert await _rows(tenant) == []


async def test_recall_makes_one_provider_attempt_and_degrades_to_keyword_when_the_provider_is_down(
    tenant: Tenant,
) -> None:
    """Fails when recall_memory retries a provider that answers 503 (more than one request reaches it), or does not
    fall back to keyword recall of the stored archival memory."""
    content = "Project BLUEHERON launches in March."
    memory_id = _saved_id(
        _result(await _run(tenant, save_memory, {"content": content, "kind": "archival"})), "Memory saved."
    )

    async with _unavailable_provider() as stub:
        recalled = json.loads(_result(await _run(tenant, recall_memory, {"query": "BLUEHERON"})))

    assert len(stub.requests) == 1
    assert stub.requests[0]["input"] == ["BLUEHERON"]
    assert [(item["id"], item["content"], item["kind"]) for item in recalled] == [(memory_id, content, "archival")]
