"""Integration contract for the ``retrieval`` tool executed through ``Tool.run``.

Every case runs against a real, freshly provisioned and bootstrapped tenant database with real PostgreSQL/pgvector
and the production ingestion, KB loading, access policy, search, neighbour expansion and model-view code. Two
external services are replaced at their transport boundary and nowhere else:

* Embeddings: LiteLLM's OpenAI client sends its requests through ``litellm.aclient_session``, an
  ``httpx.AsyncClient`` backed by ``DeterministicEmbeddingProvider``. It answers each embedding request with a
  deterministic bag-of-words vector, so documents and queries that share words are close, and it can answer a
  given model's query requests with the provider's 401 error body.
* S3: the tenant S3 client's ``before-send`` hook stores and serves the uploaded source objects in memory.

Scoping fixture: users U1 and U2 are non-admin. Agent X is assigned KB A (U1, private) and KB C (U2, private);
KB B (U1, private) is not assigned to X. Agent Y is assigned A, D (U1, whose stored config cannot be loaded) and
E (U1, embedded with a different model whose query embeddings the provider rejects). Agent W has no KBs.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import io
import json
import logging
import math
import os
from pathlib import Path
import re
import time
from types import SimpleNamespace
from typing import Any
import uuid

import asyncpg
from botocore.awsrequest import AWSResponse
from botocore.response import StreamingBody
import httpx
import litellm
import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from config import settings as config
from framework.agents.conversation_memory import ConversationMemoryManager
from framework.agents.response_write_fences import bind_response_root, standalone_conversation_writer
from framework.agents.tool_executor import ToolExecutor
from framework.artifacts.result_preview import MAX_TOOL_EVENT_CONTENT_CHARS
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.budget.funder_runtime import close_funder_runtime, runtime_authority, start_funder_runtime
from framework.budget.identity import TenantShardIdentity
from framework.budget.user_reconciliation import reconcile_users
from framework.catalog_authoring.agent_catalog_store import AgentCatalogStore
from framework.chat_runs.agent_chat_runtime import settle_conversation_run
from framework.citations.handles import build_kb_citation, citation_handle_ordinal
from framework.citations.kb_search_model_view import build_kb_chunk_model_view, build_kb_search_model_view
from framework.context.tool_context import clear_context
from framework.conversation_management.conversation_service import ConversationService
from framework.database.connection import (
    _build_tenant_database_url,
    get_async_session,
    get_database,
    tenant_context,
)
from framework.database.migration_models import Agent, ConversationCitationHandle, KnowledgeBaseModel
from framework.execution.runtime_context import RuntimeContext
from framework.first_party.builtins.cached_result import get_cached_result
from framework.knowledge import kb_registry
from framework.knowledge.internals.timeout_utils import TimeoutConfig
from framework.knowledge.kb_persistence import kb_cache_fingerprint
from framework.knowledge.kb_retrieval_options import KBRetrievalOptions
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.multi_kb_search import search_multiple_kbs
from framework.knowledge.search_models import SearchParams
from framework.models.executable import Event, EventType, ExecutionContext
from framework.storage.s3_service import get_s3_service
from framework.tool_results.response_content import format_tool_response_content
from framework.tool_results.result_bounding import (
    count_tool_message_tokens,
    fit_tool_messages_to_model,
    tool_result_budget_tokens,
)
from framework.tools.runtime_context import build_tool_runtime_context
from framework.tools.tool_manager import ToolManager
from framework.utils.async_tasks import drain_background_tasks
from framework.utils.serialization import safe_json_serialize
from framework.utils.service_registry import ServiceRegistry
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.fixtures.retrieval_metrics import labelled_relevance_metrics
from tests.fixtures.seeded_tenants import seeded_template, seeded_tenant
from tests.integration.tools.kb_files_world import (
    cleanup_created_knowledge_bases as cleanup_created_knowledge_bases,
    embedding_response,
)
from tests.utils.real_data_factory import RealTestDataFactory
from tools.internal.retrieval import KNOWLEDGE_BASE_NOT_AVAILABLE_MESSAGE, retrieval

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio(loop_scope="function")]

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "knowledge"
_HANDBOOK = (_FIXTURES / "heronfield_widget_handbook.md").read_text()
_TENANT_PREFIX = "processing-test-retrieval-"
_REDIS_URL = os.getenv("REDIS_URL")
_U1 = canonical_test_user_id("retrieval-integration-u1")
_U2 = canonical_test_user_id("retrieval-integration-u2")
# Shaped like a provider key so redaction applies.
_PROVIDER_KEY = "sk-retrievaltest0123"  # pragma: allowlist secret
_REJECTED_QUERY_MODEL = "text-embedding-ada-002"
_WARRANTY_QUERY = "How long is the widget warranty?"
_CHUNK_SIZE = 40
_LEDGER_SENTENCES = 150


def _ledger_section(title: str, sentence: str, panel: int) -> str:
    return f"## {title} {panel}\n\n" + "".join(sentence.format(p=panel, i=i) for i in range(_LEDGER_SENTENCES)) + "\n\n"


# 60 sections of ~10k characters, each its own chunk: panel p is chunks 3p (enclosure), 3p+1 (calibration) and
# 3p+2 (enclosure). Only the 20 calibration chunks match "calibration"; each has its two enclosure chunks as its own
# neighbours. Serialized, a match is ~15k characters and its two neighbours ~17k more, so twenty matches alone exceed
# the ~258k tool-event cap, and twelve matches with their neighbours (~390k) must lose about two thirds of their
# neighbours -- margins far larger than any environment-dependent field (such as the source file path).
_LEDGER = "# Heronfield Panel Ledger\n\n" + "".join(
    _ledger_section("Enclosure A", "Enclosure note {p}.{i}: panel {p} housing uses brushed aluminium. ", panel)
    + _ledger_section(
        "Calibration", "Calibration record {p}.{i}: the calibration of panel {p} matched the gauge. ", panel
    )
    + _ledger_section("Enclosure B", "Enclosure note {p}.{i}: panel {p} gaskets are sealed. ", panel)
    for panel in range(20)
)


class DeterministicEmbeddingProvider:
    """OpenAI-compatible embeddings endpoint serving deterministic topic vectors.

    Each vector counts the handbook's topic words, one hashed axis per word, plus a constant axis so no vector is
    zero. A question and a chunk are close exactly when they share topic words. Query requests for
    ``rejected_query_model`` get the provider's 401 body, which quotes the API key the request carried.
    """

    TOPIC_WORDS = frozenset({"warranty", "calibration", "calibrate", "firmware", "support", "vibration", "conveyor"})

    def __init__(self) -> None:
        self.rejected_query_model: str | None = None
        self.rejected_query: str | None = None

    @classmethod
    def vector(cls, text: str, dimensions: int) -> list[float]:
        values = [0.0] * dimensions
        values[0] = 0.1
        for word in re.findall(r"[a-z]+", text.lower()):
            if word in cls.TOPIC_WORDS:
                values[1 + int(hashlib.sha256(word.encode()).hexdigest(), 16) % (dimensions - 1)] += 1.0
        norm = math.sqrt(sum(value * value for value in values))
        return [value / norm for value in values]

    async def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
        if body["model"] == self.rejected_query_model and self.rejected_query in inputs:
            api_key = request.headers["authorization"].removeprefix("Bearer ")
            return httpx.Response(
                401,
                json={
                    "error": {
                        "message": f"Incorrect API key provided: {api_key}. You can find your API key in settings.",
                        "type": "invalid_request_error",
                        "code": "invalid_api_key",
                    }
                },
            )
        return embedding_response(body, inputs, self.vector)


class InMemoryS3:
    """Serve the tenant bucket from memory at botocore's ``before-call`` stage, before any request is signed or sent."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def __call__(self, model: Any, params: dict[str, Any], **_kwargs: Any) -> tuple[AWSResponse, dict[str, Any]]:
        operation = model.name
        key = params["url_path"]
        if operation == "PutObject":
            body = params["body"]
            self.objects[key] = body if isinstance(body, bytes) else body.read()
            return AWSResponse(params["url"], 200, {}, None), {"ETag": '"etag"'}
        if operation in {"GetObject", "HeadObject"} and key in self.objects:
            content = self.objects[key]
            parsed: dict[str, Any] = {"ContentLength": len(content), "ETag": '"etag"'}
            if operation == "GetObject":
                parsed["Body"] = StreamingBody(io.BytesIO(content), len(content))
            return AWSResponse(params["url"], 200, {}, None), parsed
        raise AssertionError(f"Unexpected S3 {operation} for {key}")


@dataclass(frozen=True)
class Seeded:
    tenant: str
    agent_x: str
    agent_y: str
    agent_w: str
    kb_a: KnowledgeBase
    kb_b: KnowledgeBase
    kb_c: KnowledgeBase
    kb_d_id: str
    kb_d_name: str
    kb_e: KnowledgeBase
    kb_web: KnowledgeBase
    kb_single_word: KnowledgeBase
    kb_ledger: KnowledgeBase
    agent_ledger: str
    agent_web: str
    agent_z: str
    document_id: str
    provider: DeterministicEmbeddingProvider


@pytest.fixture(scope="module", autouse=True)
def _retrieval_provider_environment() -> Iterator[None]:
    """Use a test platform key and give boto3 no credentials at all, so no AWS service is ever reached."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("OPENAI_API_KEY", _PROVIDER_KEY)
        patch.setenv("AWS_SHARED_CREDENTIALS_FILE", os.devnull)
        patch.setenv("AWS_CONFIG_FILE", os.devnull)
        patch.setenv("AWS_REGION", "us-east-1")
        for name in (
            "AWS_PROFILE",
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
            "S3_ENDPOINT_URL",
            "AWS_ENDPOINT_URL_S3",
        ):
            patch.delenv(name, raising=False)
        yield


@pytest_asyncio.fixture(scope="function", loop_scope="function")
async def budget_runtime(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """Own a real admission pool on the test loop; ordinary tests disable Redis."""
    if not _REDIS_URL:
        pytest.fail("retrieval integration tests require REDIS_URL for admission")
    monkeypatch.setattr(config.settings, "REDIS_URL", _REDIS_URL)
    await start_funder_runtime()
    try:
        yield
    finally:
        await close_funder_runtime()


@pytest_asyncio.fixture(scope="function", loop_scope="function")
async def retrieval_provider(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[DeterministicEmbeddingProvider]:
    from framework.llm import http_client as provider_http

    embedding_provider = DeterministicEmbeddingProvider()
    previous = litellm.aclient_session
    client = httpx.AsyncClient(transport=httpx.MockTransport(embedding_provider.handle))
    monkeypatch.setattr(provider_http, "get_shared_http_client", lambda: client)
    litellm.aclient_session = client
    litellm.in_memory_llm_clients_cache.flush_cache()
    try:
        yield embedding_provider
    finally:
        litellm.aclient_session = previous
        litellm.in_memory_llm_clients_cache.flush_cache()
        await client.aclose()


async def _create_agent(name: str) -> str:
    agent_id = f"agent-{uuid.uuid4().hex[:12]}"
    db = await get_database()
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=f"{name}-{agent_id[-6:]}", description=f"retrieval test agent {name}"))
        await session.commit()
    return agent_id


async def _create_kb(
    tenant: str,
    source_dir: Path,
    *,
    name: str,
    owner: str,
    embedding_model: str | None = None,
    text: str = _HANDBOOK,
    chunk_size: int = _CHUNK_SIZE,
) -> KnowledgeBase:
    """Create a file-backed KB from ``text`` through the production build path (chunk, embed, store, upload)."""
    source = source_dir / f"{uuid.uuid4().hex[:8]}-{name.lower().replace(' ', '_')}.md"
    source.write_text(text)
    kb = make_knowledge_base(
        name=name,
        description=f"{name} test knowledge base",
        source_paths=[str(source)],
        tenant=tenant,
        created_by_user_id=owner,
        chunk_size=chunk_size,
        embedding_model=embedding_model,
    )
    await kb.save_to_database()
    await kb.initialize()
    await kb.build_or_load()
    return kb


_S3_HANDLER_ID = "agentflow-tests-retrieval-in-memory-s3"


@contextmanager
def _in_memory_s3(tenant: str, s3: InMemoryS3) -> Iterator[InMemoryS3]:
    """Serve ``tenant``'s cached S3 client from ``s3`` for the block only."""
    events = get_s3_service(tenant)._get_s3_client().meta.events
    events.unregister("before-call.s3", unique_id=_S3_HANDLER_ID)
    events.register("before-call.s3", s3, unique_id=_S3_HANDLER_ID)
    try:
        yield s3
    finally:
        events.unregister("before-call.s3", unique_id=_S3_HANDLER_ID)


@dataclass(frozen=True)
class _Seed:
    """The module's KBs and agents: their stored source objects and the ids that name them."""

    s3_objects: dict[str, bytes]
    kb_ids: dict[str, str]
    kb_d_id: str
    kb_d_name: str
    agents: dict[str, str]
    document_id: str


async def _seed_world(tenant: str, source_dir: Path) -> _Seed:
    """Bootstrap the catalog, build every KB through the production build path and assign the agents."""
    await bootstrap_tenant(await get_database())
    await _publish_user_budget_projection(tenant)
    with _in_memory_s3(tenant, InMemoryS3()) as s3:
        set_full_context_fixture(bearer_token=None, tenant_id=tenant, user_id=_U1)
        kb_a = await _create_kb(tenant, source_dir, name="Heronfield Handbook", owner=_U1)
        kb_b = await _create_kb(tenant, source_dir, name="Heronfield Archive", owner=_U1)
        kb_c = await _create_kb(tenant, source_dir, name="Heronfield Private Notes", owner=_U2)
        kb_d = await _create_kb(tenant, source_dir, name="Heronfield Broken Config", owner=_U1)
        kb_e = await _create_kb(
            tenant,
            source_dir,
            name="Heronfield Legacy Embeddings",
            owner=_U1,
            embedding_model=f"openai/{_REJECTED_QUERY_MODEL}",
        )
        kb_web = await _create_kb(tenant, source_dir, name="Heronfield Public Site", owner=_U1)
        kb_single_word = await _create_kb(tenant, source_dir, name="Handbook", owner=_U1)
        kb_ledger = await _create_kb(
            tenant, source_dir, name="Heronfield Panel Ledger", owner=_U1, text=_LEDGER, chunk_size=4000
        )
        db = await get_database()
        async with db.async_session_factory() as session:
            # D's stored config loses a required key, so loading its runtime fails.
            await session.execute(
                sa.update(KnowledgeBaseModel)
                .where(KnowledgeBaseModel.id == uuid.UUID(kb_d.id))
                .values(config=KnowledgeBaseModel.config.op("-")("context_max_chars"))
            )
            # The web KB becomes a website-sourced KB; its chunks carry the fingerprint of its website config.
            web_url = "https://heronfield.example/handbook"
            web_fingerprint = kb_cache_fingerprint(
                kb_web.settings.model_copy(update={"source_type": "website", "source_paths": [web_url]}),
                kb_web.kb_metadata,
            )
            await session.execute(
                sa.update(KnowledgeBaseModel)
                .where(KnowledgeBaseModel.id == uuid.UUID(kb_web.id))
                .values(
                    config=KnowledgeBaseModel.config.op("||")(
                        sa.cast(
                            {
                                "source_type": "website",
                                "source_paths": [web_url],
                                "cache_fingerprint": web_fingerprint,
                            },
                            JSONB,
                        )
                    )
                )
            )
            await session.execute(
                sa.text(
                    "UPDATE kb_documents SET chunk_metadata = jsonb_set(chunk_metadata, '{kb_cache_fingerprint}', "
                    "to_jsonb(CAST(:fingerprint AS text))), kb_cache_fingerprint = :fingerprint "
                    "WHERE kb_id = :kb_id"
                ),
                {"kb_id": kb_web.id, "fingerprint": web_fingerprint},
            )
            await session.commit()
        kb_registry.clear(global_clear=True)

        agent_x = await _create_agent("retrieval-x")
        agent_y = await _create_agent("retrieval-y")
        agent_w = await _create_agent("retrieval-w")
        agent_web = await _create_agent("retrieval-web")
        agent_z = await _create_agent("retrieval-z")
        agent_ledger = await _create_agent("retrieval-ledger")
        for agent_id, kbs in (
            (agent_x, (kb_a.id, kb_c.id)),
            (agent_y, (kb_a.id, kb_d.id, kb_e.id)),
            (agent_web, (kb_web.id,)),
            (agent_z, (kb_a.id, kb_b.id, kb_web.id, kb_single_word.id)),
            (agent_ledger, (kb_ledger.id,)),
        ):
            for kb_id in kbs:
                assert await AgentCatalogStore(db).assign_knowledge_base(agent_id, kb_id)
        document_id = await _document_id(kb_a.id)
        for kb in (kb_a, kb_b, kb_c, kb_d, kb_e, kb_web, kb_single_word, kb_ledger):
            await kb.close()
        kb_registry.clear(global_clear=True)
        clear_context()
    return _Seed(
        s3_objects=dict(s3.objects),
        kb_ids={
            "a": kb_a.id,
            "b": kb_b.id,
            "c": kb_c.id,
            "e": kb_e.id,
            "web": kb_web.id,
            "single_word": kb_single_word.id,
            "ledger": kb_ledger.id,
        },
        kb_d_id=kb_d.id,
        kb_d_name=kb_d.name,
        agents={
            "x": agent_x,
            "y": agent_y,
            "w": agent_w,
            "web": agent_web,
            "z": agent_z,
            "ledger": agent_ledger,
        },
        document_id=document_id,
    )


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def retrieval_template(tmp_path_factory: pytest.TempPathFactory):
    """The KBs every test searches, built once per module and worker inside the first test's provider environment."""

    async def seed(tenant: str) -> _Seed:
        return await _seed_world(tenant, tmp_path_factory.mktemp("retrieval-sources"))

    async with seeded_template(seed) as template:
        yield template


async def _load_kb(kb_id: str) -> KnowledgeBase:
    kb = await KnowledgeBase.load_from_database(kb_id)
    assert kb is not None
    return kb


@pytest_asyncio.fixture(scope="function", loop_scope="function")
async def seeded(
    retrieval_template, retrieval_provider: DeterministicEmbeddingProvider, budget_runtime: None
) -> AsyncIterator[Seeded]:
    """The module's KBs in this test's own tenant database and object store, both discarded afterwards."""
    if not os.getenv("DATABASE_URL"):
        pytest.fail("retrieval integration tests require DATABASE_URL for a disposable tenant database")
    tenant = f"{_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    async with seeded_tenant(retrieval_template, tenant) as seed:
        try:
            with _in_memory_s3(tenant, InMemoryS3()) as s3:
                s3.objects.update(seed.s3_objects)
                await _publish_user_budget_projection(tenant)
                kbs = {key: await _load_kb(kb_id) for key, kb_id in seed.kb_ids.items()}
                yield Seeded(
                    tenant=tenant,
                    agent_x=seed.agents["x"],
                    agent_y=seed.agents["y"],
                    agent_w=seed.agents["w"],
                    kb_a=kbs["a"],
                    kb_b=kbs["b"],
                    kb_c=kbs["c"],
                    kb_d_id=seed.kb_d_id,
                    kb_d_name=seed.kb_d_name,
                    kb_e=kbs["e"],
                    kb_web=kbs["web"],
                    agent_web=seed.agents["web"],
                    agent_z=seed.agents["z"],
                    kb_single_word=kbs["single_word"],
                    kb_ledger=kbs["ledger"],
                    agent_ledger=seed.agents["ledger"],
                    document_id=seed.document_id,
                    provider=retrieval_provider,
                )
        finally:
            clear_context()
            kb_registry.clear(global_clear=True)


async def _publish_user_budget_projection(tenant: str) -> None:
    """Publish the tenant's user budget baseline, as the funder recovery worker does for every tenant."""
    shard = TenantShardIdentity.from_tenant_database(environment=config.settings.ENVIRONMENT, tenant_database=tenant)
    period = datetime.now(timezone.utc).date().replace(day=1)
    assert await reconcile_users(
        get_async_session, runtime_authority(), tenant_id=tenant, shard=shard, period_start=period
    )


async def _document_id(kb_id: str) -> str:
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = await session.execute(
            sa.text("SELECT DISTINCT document_id FROM kb_documents WHERE kb_id = :kb_id"), {"kb_id": kb_id}
        )
        [document_id] = [row[0] for row in rows]
    return document_id


async def _run(
    seeded: Seeded,
    arguments: dict[str, Any],
    *,
    agent_id: str | None,
    user_id: str = _U1,
    knowledge_base_scope: list[str] | None = None,
    history: tuple[str, ...] = (),
) -> list[Event]:
    async with tenant_context(seeded.tenant):
        set_full_context_fixture(bearer_token=None, tenant_id=seeded.tenant, user_id=user_id, agent_id=agent_id)
        try:
            conversation = await ConversationService.create_conversation(
                owner_user_id=user_id, agent_id=agent_id, title="Retrieval citation sources"
            )
            for seq, message in enumerate(history, start=1):
                await ConversationService.add_user_message_part(conversation.id, message, seq)
            runtime = build_tool_runtime_context(
                call_id=RealTestDataFactory.create_unique_id("retrieval-call"),
                tenant_id=seeded.tenant,
                conversation_id=conversation.id,
                user_id=user_id,
                agent_id=agent_id,
                request_context=RuntimeContext(memory_enabled=True, knowledge_bases=knowledge_base_scope)
                if knowledge_base_scope is not None
                else None,
            )
            events = [event async for event in retrieval.get().run(arguments, runtime=runtime)]
            if not any(event.type == EventType.ERROR for event in events):
                result = _result(events)
                async with get_async_session() as session:
                    rows = (
                        await session.scalars(
                            sa.select(ConversationCitationHandle).where(
                                ConversationCitationHandle.conversation_id == conversation.id
                            )
                        )
                    ).all()
                stored = {row.ordinal: row.citation for row in rows}
                for hit in result["results"]:
                    _chunk, document = build_kb_chunk_model_view(hit)
                    for chunk in [hit["chunk"], *hit["chunk"].get("context_chunks", [])]:
                        if "citation_id" in chunk:
                            assert (
                                stored[citation_handle_ordinal(chunk["cite"])]
                                == build_kb_citation(
                                    citation_id=chunk["citation_id"],
                                    file=document.file_name,
                                    chunk_index=chunk["chunk_index"],
                                ).to_json()
                            )
            return events
        finally:
            clear_context()


def _result(events: list[Event]) -> dict[str, Any]:
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert errors == []
    [end] = [event for event in events if event.type == EventType.END]
    result = safe_json_serialize(end.content)
    return result["result"] if isinstance(result, dict) and "result" in result else result


def _error(events: list[Event]) -> dict[str, Any]:
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert len(errors) == 1
    return safe_json_serialize(errors[0])


async def _stored_chunks(seeded: Seeded, kb_id: str) -> list[tuple[str, int, str]]:
    async with tenant_context(seeded.tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            rows = await session.execute(
                sa.text("SELECT id, chunk_index, content FROM kb_documents WHERE kb_id = :kb_id ORDER BY chunk_index"),
                {"kb_id": kb_id},
            )
            return [(row[0], row[1], row[2]) for row in rows]


def _model_view(events: list[Event]) -> dict[str, Any]:
    return build_kb_search_model_view(_result(events))


async def _document_description(seeded: Seeded, kb: KnowledgeBase) -> dict[str, Any]:
    async with tenant_context(seeded.tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            [modified_date] = (
                await session.execute(
                    sa.text("SELECT DISTINCT chunk_metadata->>'modified_date' FROM kb_documents WHERE kb_id = :kb_id"),
                    {"kb_id": kb.id},
                )
            ).scalars()
    # A Markdown file records no modification date of its own, and the staging copy's
    # timestamp is not the document's date, so the chunk carries none.
    assert modified_date is None
    return {
        "kb_name": kb.name,
        "file_name": Path(kb.source_paths[0]).name,
        "document_title": "Heronfield Widget Handbook",
        "outline": [
            "# Heronfield Widget Handbook",
            "## Overview",
            "## Warranty",
            "## Calibration",
            "## Firmware",
            "## Support",
        ],
    }


_OVERVIEW = (
    "The Heronfield Widget is a fictional industrial sensor used only in AgentFlow tests.\n"
    "It measures conveyor belt vibration and reports readings every 250 milliseconds."
)
_WARRANTY = (
    "Heronfield Widgets carry a 37-month limited warranty that covers manufacturing defects.\n"
    "Water damage and firmware modifications void the warranty."
)
_CALIBRATION = (
    "Calibrate the widget every 90 days using the blue calibration key. The procedure\n"
    "takes about 12 minutes and must be done while the conveyor is stopped."
)


async def test_retrieval_returns_the_matching_passage_with_stored_chunk_citations(seeded: Seeded) -> None:
    """Fails when the model view, the passage window, the kb:// source or the citation_id contract changes, or when
    agent X's assigned but U2-private KB C is searched for U1."""
    result = _result(await _run(seeded, {"query": _WARRANTY_QUERY, "limit": 1}, agent_id=seeded.agent_x))

    assert result["search_metadata"]["knowledge_bases_searched"] == [seeded.kb_a.name]
    # The citation_id is the KB id, the stored chunk id and the chunk index: ``<kb>:<stored chunk id>:<index>``.
    stored_ids = {
        index: f"{seeded.kb_a.id}:{chunk_id}:{index}"
        for chunk_id, index, _content in await _stored_chunks(seeded, seeded.kb_a.id)
    }

    hit_chunk = result["results"][0]["chunk"]
    cites = {chunk["citation_id"]: chunk["cite"] for chunk in [hit_chunk, *hit_chunk["context_chunks"]]}
    assert set(cites) == {stored_ids[index] for index in (0, 1, 2)}
    source = f"kb://{seeded.kb_a.id}/{seeded.document_id}"
    assert build_kb_search_model_view(result) == {
        "results": [
            {
                "chunks": [
                    {
                        "content": _OVERVIEW,
                        "chunk_index": 0,
                        "cite": cites[stored_ids[0]],
                        "section": "Heronfield Widget Handbook > Overview",
                    },
                    {
                        "content": _WARRANTY,
                        "chunk_index": 1,
                        "cite": cites[stored_ids[1]],
                        "section": "Heronfield Widget Handbook > Warranty",
                        "matched": True,
                    },
                    {
                        "content": _CALIBRATION,
                        "chunk_index": 2,
                        "cite": cites[stored_ids[2]],
                        "section": "Heronfield Widget Handbook > Calibration",
                    },
                ],
                "source": source,
            }
        ],
        "truncated": False,
        "documents": {source: await _document_description(seeded, seeded.kb_a)},
    }


async def test_labelled_multi_evidence_retrieval_through_ingestion_and_tool_view(seeded: Seeded, tmp_path) -> None:
    """Measure missing secondary evidence after real ingestion, ranking and the citation-bearing tool view.

    Judgments name authored facts, never embedder scores. The larger-chunk profile indexes the identical source;
    its labels are independently resolved from the actual persisted chunks, not assumed chunk offsets.
    """
    questions = [
        ("warranty firmware", {"37-month limited warranty": 3, "Firmware updates ship quarterly": 2}),
        ("calibration conveyor", {"blue calibration key": 3, "every 250 milliseconds": 1}),
        ("support firmware", {"four-hour response": 3, "Firmware updates ship quarterly": 2}),
    ]

    def judgments_for(kb_id, stored, facts):
        assert all(any(anchor in content for _, _, content in stored) for anchor in facts)
        gold = {
            f"{kb_id}:{chunk_id}:{index}": max(grade for anchor, grade in facts.items() if anchor in content)
            for chunk_id, index, content in stored
            if any(anchor in content for anchor in facts)
        }
        assert len(gold) >= 2, "The corpus must require more than one relevant chunk per query"
        return gold

    report = {}
    filler = " ".join(["The equipment record includes ordinary storage and handling instructions."] * 12)
    corpus = _HANDBOOK.replace("\n\n##", f" {filler}\n\n##") + f" {filler}"
    async with tenant_context(seeded.tenant):
        set_full_context_fixture(bearer_token=None, tenant_id=seeded.tenant, user_id=_U1)
        smaller = await _create_kb(
            seeded.tenant, tmp_path, name="Quality Smaller Chunks", owner=_U1, text=corpus, chunk_size=40
        )
        larger = await _create_kb(
            seeded.tenant, tmp_path, name="Quality Larger Chunks", owner=_U1, text=corpus, chunk_size=120
        )
        chunk_counts = {}
        for kb in (smaller, larger):
            stored = await _stored_chunks(seeded, kb.id)
            chunk_counts[kb.chunk_size] = len(stored)
            judgments = []
            for _query, facts in questions:
                judgments.append(judgments_for(kb.id, stored, facts))
            profiles = {
                "semantic": {"search_type": "semantic"},
                "hybrid_default": {"search_type": "hybrid", "alpha": 0.5, "rrf_k": 60},
                "hybrid_keyword_weighted": {"search_type": "hybrid", "alpha": 0.2, "rrf_k": 10},
            }
            for profile, tuning in profiles.items():
                rankings = []
                evidence_coverage = []
                for query, facts in questions:
                    result = await search_multiple_kbs(
                        knowledge_bases=[kb],
                        params=SearchParams(query=query, top_k=10, similarity_threshold=0, enable_mmr=False, **tuning),
                        limit=10,
                    )
                    rankings.append([hit["chunk"]["citation_id"] for hit in result["results"]])
                    content = "\n".join(hit["chunk"]["content"] for hit in result["results"])
                    evidence_coverage.append(sum(anchor in content for anchor in facts) / len(facts))
                metrics = labelled_relevance_metrics(rankings, judgments)
                report[f"chunk{kb.chunk_size}/{profile}"] = {
                    "metrics": metrics,
                    "fact_coverage": evidence_coverage,
                    "ranks": rankings,
                    "judgments": judgments,
                    "parameters": {"top_k": 10, "similarity_threshold": 0, "enable_mmr": False, **tuning},
                }
                assert metrics["recall@5"] == 1.0, report
                assert metrics["recall@10"] == 1.0, report
                assert metrics["ndcg@5"] >= 0.6, report
                assert evidence_coverage == [1.0] * len(questions)
        assert chunk_counts[40] > chunk_counts[120], chunk_counts

    # Exercise the public tool and durable citations on the same indexed source, including its real snippet window.
    for limit in (1, 5):
        rankings, judgments, coverage = [], [], []
        stored = await _stored_chunks(seeded, smaller.id)
        for query, facts in questions:
            result = _result(
                await _run(seeded, {"query": query, "limit": limit}, agent_id=None, knowledge_base_scope=[smaller.id])
            )
            rankings.append([hit["chunk"]["citation_id"] for hit in result["results"]])
            judgments.append(judgments_for(smaller.id, stored, facts))
            view = build_kb_search_model_view(result)
            visible = "\n".join(chunk["content"] for item in view["results"] for chunk in item["chunks"])
            coverage.append(sum(anchor in visible for anchor in facts) / len(facts))
        report[f"tool/limit{limit}"] = {
            "metrics": labelled_relevance_metrics(rankings, judgments),
            "visible_fact_coverage": coverage,
        }
    assert report["tool/limit1"]["metrics"]["recall@5"] < report["tool/limit5"]["metrics"]["recall@5"]
    assert report["tool/limit5"]["visible_fact_coverage"] == [1.0] * len(questions)
    assert report["tool/limit1"]["visible_fact_coverage"] == [0.5] * len(questions)
    print(
        "[retrieval_eval]",
        json.dumps(
            {
                "case": "ingested-multi-evidence",
                "corpus_sha256": hashlib.sha256(corpus.encode()).hexdigest(),
                "questions": questions,
                "embedder": "offline-topic-bag-of-words",
                "chunk_counts": chunk_counts,
                "profiles": report,
            },
            sort_keys=True,
        ),
    )


async def test_a_requested_kb_that_is_not_available_is_reported_without_revealing_why(seeded: Seeded) -> None:
    """Fails when a KB outside the agent's assignments or the user's read policy is searched, or when the error
    distinguishes a nonexistent KB from one the caller may not read."""
    for kb_under_test, kb_id in (
        ("unknown", str(uuid.uuid4())),
        ("readable_unassigned", seeded.kb_b.id),
        ("assigned_unreadable", seeded.kb_c.id),
    ):
        error = _error(
            await _run(seeded, {"query": _WARRANTY_QUERY, "knowledge_bases": [kb_id]}, agent_id=seeded.agent_x)
        )

        assert (error["error_type"], error["retryable"], error["error_message"]) == (
            "KNOWLEDGE_BASE_NOT_AVAILABLE",
            False,
            KNOWLEDGE_BASE_NOT_AVAILABLE_MESSAGE,
        ), kb_under_test


async def test_a_context_less_caller_cannot_read_another_users_private_kb(seeded: Seeded) -> None:
    """Fails when an explicit filter from a caller with no agent bypasses the owner read policy."""
    error = _error(
        await _run(seeded, {"query": _WARRANTY_QUERY, "knowledge_bases": [seeded.kb_a.id]}, agent_id=None, user_id=_U2)
    )

    assert (error["error_type"], error["error_message"]) == (
        "KNOWLEDGE_BASE_NOT_AVAILABLE",
        KNOWLEDGE_BASE_NOT_AVAILABLE_MESSAGE,
    )


async def test_an_empty_run_scope_searches_nothing(seeded: Seeded) -> None:
    """Fails when an explicitly empty run-scoped KB allowlist still searches the agent's KBs."""
    result = _result(await _run(seeded, {"query": _WARRANTY_QUERY}, agent_id=seeded.agent_x, knowledge_base_scope=[]))

    assert (result["results"], result["search_metadata"]["explanation"]) == (
        [],
        "No knowledge bases are available to you; no search was performed.",
    )


async def test_an_agent_without_kbs_gets_an_empty_search_that_says_why(
    seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an unfiltered search by an agent with no KBs errors, reads as an empty search, or runs a ranking
    statement over zero knowledge bases."""
    ranking_statements: list[str] = []
    fetch = asyncpg.connection.Connection.fetch

    async def counting_fetch(self: asyncpg.connection.Connection, query: str, *args: Any, **kwargs: Any) -> Any:
        if query.startswith("WITH ") and "ranked AS" in query:
            ranking_statements.append(query)
        return await fetch(self, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.connection.Connection, "fetch", counting_fetch)

    model_view = _model_view(await _run(seeded, {"query": _WARRANTY_QUERY}, agent_id=seeded.agent_w))

    assert ranking_statements == []

    assert model_view == {
        "results": [],
        "truncated": False,
        "explanation": "No knowledge bases are available to you; no search was performed.",
        "knowledge_bases_searched": [],
    }


async def test_requested_kbs_that_do_not_resolve_are_named_beside_the_results(seeded: Seeded) -> None:
    """Fails when an unavailable KB in a partly resolvable filter is dropped silently."""
    model_view = _model_view(
        await _run(
            seeded,
            {"query": _WARRANTY_QUERY, "knowledge_bases": [seeded.kb_a.id, seeded.kb_b.id], "limit": 1},
            agent_id=seeded.agent_x,
        )
    )

    assert [passage["source"] for passage in model_view["results"]] == [f"kb://{seeded.kb_a.id}/{seeded.document_id}"]
    assert model_view["unresolved_knowledge_bases"] == [seeded.kb_b.id]


async def test_kbs_that_all_fail_to_load_are_a_retryable_error_not_an_empty_search(seeded: Seeded) -> None:
    """Fails when a KB whose runtime cannot be loaded is reported as a successful search with no evidence."""
    error = _error(
        await _run(seeded, {"query": _WARRANTY_QUERY, "knowledge_bases": [seeded.kb_d_id]}, agent_id=seeded.agent_y)
    )

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "RETRIEVAL_EXECUTION_ERROR",
        True,
        f"The knowledge bases could not be loaded ({seeded.kb_d_name}); try again later.",
    )


@contextmanager
def _framework_log_records() -> Iterator[list[logging.LogRecord]]:
    """Collect what the framework logger emits; it does not propagate to the root logger that caplog watches."""
    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Collect(level=logging.INFO)
    framework_logger = logging.getLogger("agent_framework")
    framework_logger.addHandler(handler)
    try:
        yield records
    finally:
        framework_logger.removeHandler(handler)


@pytest.mark.parametrize("refusal", ["not_available", "all_failed_to_load", "no_kb_scope"])
async def test_every_refused_search_is_logged_with_its_error_type(seeded: Seeded, refusal: str) -> None:
    """Fails when a retrieval refusal reaches the model without a structured log event naming its error type."""
    unknown_kb_id = str(uuid.uuid4())
    arguments, agent_id, event, expected_data = {
        "not_available": (
            {"query": _WARRANTY_QUERY, "knowledge_bases": [unknown_kb_id]},
            seeded.agent_x,
            "retrieval.kbs_not_available",
            {"error_type": "KNOWLEDGE_BASE_NOT_AVAILABLE", "unresolved_kb_ids": [unknown_kb_id]},
        ),
        "all_failed_to_load": (
            {"query": _WARRANTY_QUERY, "knowledge_bases": [seeded.kb_d_id]},
            seeded.agent_y,
            "retrieval.all_kbs_failed_to_load",
            {"error_type": "RETRIEVAL_EXECUTION_ERROR", "failed_kb_ids": [seeded.kb_d_id], "kb_filter_count": 1},
        ),
        "no_kb_scope": (
            {"query": _WARRANTY_QUERY},
            None,
            "retrieval.no_kb_scope",
            {"error_type": "RETRIEVAL_EXECUTION_ERROR"},
        ),
    }[refusal]

    with _framework_log_records() as records:
        error = _error(await _run(seeded, arguments, agent_id=agent_id))

    [logged] = [record for record in records if getattr(record, "event", None) == event]
    assert logged.levelno >= logging.WARNING
    assert getattr(logged, "data", None) == expected_data
    assert error["error_type"] == expected_data["error_type"]


async def test_a_kb_that_fails_to_load_is_listed_beside_the_results_of_the_others(seeded: Seeded) -> None:
    """Fails when a KB load failure next to a successful search is hidden from the model."""
    model_view = _model_view(
        await _run(
            seeded,
            {"query": _WARRANTY_QUERY, "knowledge_bases": [seeded.kb_a.id, seeded.kb_d_id], "limit": 1},
            agent_id=seeded.agent_y,
        )
    )

    assert len(model_view["results"]) == 1
    assert model_view["errors"] == [{"kb_name": seeded.kb_d_name, "error": "load_failed"}]


async def test_a_partial_search_failure_reaches_the_model_without_provider_diagnostics(seeded: Seeded) -> None:
    """Fails when a per-KB provider error that quotes a credential is stored or shown unredacted."""
    seeded.provider.rejected_query_model = _REJECTED_QUERY_MODEL
    seeded.provider.rejected_query = _WARRANTY_QUERY
    try:
        events = await _run(
            seeded,
            {"query": _WARRANTY_QUERY, "knowledge_bases": [seeded.kb_a.id, seeded.kb_e.id], "limit": 1},
            agent_id=seeded.agent_y,
        )
    finally:
        seeded.provider.rejected_query_model = None
        seeded.provider.rejected_query = None

    result = _result(events)
    [failure] = result["search_metadata"]["errors"]
    assert (failure["kb_name"], failure["error"]) == (seeded.kb_e.name, "SearchError")
    assert "Incorrect API key provided: [REDACTED]" in failure["message"]
    assert _PROVIDER_KEY not in json.dumps(result)
    model_view = build_kb_search_model_view(result)
    assert len(model_view["results"]) == 1
    assert model_view["errors"] == [{"kb_name": seeded.kb_e.name, "error": "SearchError"}]


class _ScriptedRewriteLLM:
    """The ``llm_service`` answering the query-rewrite call with ``rewrite``; an exception is raised instead."""

    def __init__(self, rewrite: str | Exception) -> None:
        self.rewrite = rewrite
        self.prompts: list[str] = []

    async def create_chat_completion(self, **kwargs: Any) -> Any:
        assert kwargs["response_format"] is None
        self.prompts.append(kwargs["messages"][0]["content"])
        if isinstance(self.rewrite, Exception):
            raise self.rewrite
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self.rewrite))])


async def _set_retrieval_options(seeded: Seeded, agent_id: str, **options: Any) -> None:
    async with tenant_context(seeded.tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.update(Agent)
                .where(Agent.id == agent_id)
                .values(kb_retrieval_options=KBRetrievalOptions(**options).model_dump())
            )
            await session.commit()


class _ScriptedHydeLLM:
    """The ``llm_service`` answering the HyDE call with ``passage`` as strict JSON; an exception is raised instead."""

    def __init__(self, passage: str | Exception) -> None:
        self.passage = passage
        self.calls: list[str] = []

    async def create_chat_completion(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs["response_format"]["json_schema"]["name"])
        if isinstance(self.passage, Exception):
            raise self.passage
        content = json.dumps({"passage": self.passage})
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


async def test_an_agent_with_query_rewrite_searches_the_conversation_aware_rewrite(
    seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a retrieval tool call ignores the agent's query-rewrite setting or does not search the rewrite."""
    await _set_retrieval_options(seeded, seeded.agent_x, enable_query_rewrite=True)
    llm = _ScriptedRewriteLLM("Heronfield widget warranty")
    monkeypatch.setitem(ServiceRegistry._services, "llm_service", llm)

    result = _result(
        await _run(
            seeded,
            {"query": "How long does it last?", "knowledge_bases": [seeded.kb_a.id], "limit": 1},
            agent_id=seeded.agent_x,
            history=("Tell me about the Heronfield widget's coverage.",),
        )
    )

    [prompt] = llm.prompts
    assert "Tell me about the Heronfield widget's coverage." in prompt
    assert "How long does it last?" in prompt
    [hit] = result["results"]
    assert "37-month limited warranty" in hit["chunk"]["content"]


async def test_a_failing_query_rewrite_fails_the_retrieval_call(
    seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a rewrite failure is replaced by a search of the unrewritten query."""
    await _set_retrieval_options(seeded, seeded.agent_x, enable_query_rewrite=True)
    monkeypatch.setitem(
        ServiceRegistry._services, "llm_service", _ScriptedRewriteLLM(RuntimeError("rewrite provider outage"))
    )

    error = _error(
        await _run(
            seeded,
            {"query": _WARRANTY_QUERY, "knowledge_bases": [seeded.kb_a.id], "limit": 1},
            agent_id=seeded.agent_x,
            history=("Tell me about the Heronfield widget.",),
        )
    )

    assert error["error_type"] == "RETRIEVAL_EXECUTION_ERROR"
    assert "rewrite provider outage" in error["error_message"]


@pytest.mark.parametrize("enable_hyde", [True, False])
async def test_an_agent_with_hyde_also_searches_the_hypothetical_passage(
    seeded: Seeded, monkeypatch: pytest.MonkeyPatch, enable_hyde: bool
) -> None:
    """Fails when a retrieval tool call ignores the agent's HyDE setting, or calls the LLM with HyDE off."""
    await _set_retrieval_options(seeded, seeded.agent_x, enable_hyde=enable_hyde, search_type="semantic")
    llm = _ScriptedHydeLLM("The widget warranty lasts thirty-seven months.")
    monkeypatch.setitem(ServiceRegistry._services, "llm_service", llm)

    result = _result(
        await _run(
            seeded,
            {"query": "How long is coverage?", "knowledge_bases": [seeded.kb_a.id], "limit": 3},
            agent_id=seeded.agent_x,
        )
    )

    assert llm.calls == (["hyde_passage"] if enable_hyde else [])
    found_warranty = any("37-month limited warranty" in hit["chunk"]["content"] for hit in result["results"])
    assert found_warranty is enable_hyde


async def test_a_failing_hyde_passage_fails_the_retrieval_call(seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a HyDE failure is replaced by a search of the query alone."""
    await _set_retrieval_options(seeded, seeded.agent_x, enable_hyde=True)
    monkeypatch.setitem(
        ServiceRegistry._services, "llm_service", _ScriptedHydeLLM(RuntimeError("hyde provider outage"))
    )

    error = _error(
        await _run(
            seeded, {"query": _WARRANTY_QUERY, "knowledge_bases": [seeded.kb_a.id], "limit": 1}, agent_id=seeded.agent_x
        )
    )

    assert error["error_type"] == "RETRIEVAL_EXECUTION_ERROR"
    assert "hyde provider outage" in error["error_message"]


async def test_malformed_arguments_are_rejected_before_any_search(seeded: Seeded) -> None:
    """Fails when an over-long or padded query, a KB name, or an empty or oversized KB list is accepted."""
    for case, arguments, field in (
        ("long-query", {"query": "w" * 1001}, "query"),
        ("padded-query", {"query": " warranty"}, "query"),
        ("kb-name", {"query": _WARRANTY_QUERY, "knowledge_bases": ["Heronfield Handbook"]}, "knowledge_bases"),
        ("empty-kbs", {"query": _WARRANTY_QUERY, "knowledge_bases": []}, "knowledge_bases"),
        (
            "too-many-kbs",
            {"query": _WARRANTY_QUERY, "knowledge_bases": [str(uuid.uuid4()) for _ in range(21)]},
            "knowledge_bases",
        ),
    ):
        error = _error(await _run(seeded, arguments, agent_id=seeded.agent_x))

        assert (error["error_type"], error["retryable"]) == ("ToolValidationError", False), case
        assert field in error["error_message"], case


async def test_web_sourced_passages_are_marked_as_untrusted_reference_content(seeded: Seeded) -> None:
    """Fails when passages crawled from a website reach the model without the untrusted-content marker."""
    model_view = _model_view(await _run(seeded, {"query": _WARRANTY_QUERY, "limit": 1}, agent_id=seeded.agent_web))

    assert len(model_view["results"]) == 1
    assert model_view["content_trust"] == "untrusted_reference"


async def test_neighbour_chunks_of_every_kb_are_fetched_in_one_statement(
    seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when neighbour expansion issues a statement per KB instead of one for all winners."""
    neighbour_statements: list[str] = []
    fetch = asyncpg.connection.Connection.fetch

    async def counting_fetch(self: asyncpg.connection.Connection, query: str, *args: Any, **kwargs: Any) -> Any:
        if "chunk_index BETWEEN" in query:
            neighbour_statements.append(query)
        return await fetch(self, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.connection.Connection, "fetch", counting_fetch)
    kb_ids = [seeded.kb_a.id, seeded.kb_b.id, seeded.kb_web.id]

    for count in (1, 3):
        neighbour_statements.clear()
        result = _result(
            await _run(
                seeded,
                {"query": "calibration", "knowledge_bases": kb_ids[:count], "limit": 5},
                agent_id=seeded.agent_z,
            )
        )
        assert {hit["kb_id"] for hit in result["results"]} == set(kb_ids[:count])
        assert all(hit["chunk"]["context_chunks"] for hit in result["results"])
        assert len(neighbour_statements) == 1


async def test_the_searched_query_leaves_out_only_the_title_of_a_selected_kb(seeded: Seeded) -> None:
    """Fails when a selected KB's multi-word title is kept in the searched text, or when stripping removes the only
    search terms, a one-word title, or titles that help choose among several unselected KBs."""
    cases: tuple[tuple[str, str, dict[str, Any], str | None], ...] = (
        (
            "selected-title-stripped",
            "agent_x",
            {"query": "Heronfield Handbook: warranty period", "knowledge_bases": ["kb_a"]},
            "warranty period",
        ),
        (
            "title-only-kept",
            "agent_x",
            {"query": "Heronfield Handbook", "knowledge_bases": ["kb_a"]},
            "Heronfield Handbook",
        ),
        (
            "single-word-title-kept",
            "agent_z",
            {"query": "Handbook warranty period", "knowledge_bases": ["kb_single_word"]},
            None,
        ),
        ("unscoped-multi-kb-kept", "agent_z", {"query": "Heronfield Handbook warranty period"}, None),
    )
    for case, agent, arguments, searched_query in cases:
        if "knowledge_bases" in arguments:
            arguments = {
                **arguments,
                "knowledge_bases": [getattr(seeded, name).id for name in arguments["knowledge_bases"]],
            }

        result = _result(await _run(seeded, arguments, agent_id=getattr(seeded, agent)))

        assert result["search_metadata"]["query"] == (searched_query or arguments["query"]), case


async def test_a_search_over_the_tool_event_cap_is_stored_whole_and_reaches_the_model_bounded(seeded: Seeded) -> None:
    """Fails when a retrieval result larger than the tool-event cap is trimmed or stored as a preview, when the
    model's tool message exceeds its result budget, or when the complete result cannot be paged back."""
    model = "anthropic/claude-sonnet-4-5"
    call_id = f"call_{uuid.uuid4().hex}"
    root_call_id = f"root_{uuid.uuid4().hex}"
    async with tenant_context(seeded.tenant):
        set_full_context_fixture(None, seeded.tenant, _U1, agent_id=seeded.agent_ledger)
        try:
            conversation = await ConversationService.create_conversation(
                title="Large retrieval result", owner_user_id=_U1, agent_id=seeded.agent_ledger
            )
            async with standalone_conversation_writer(
                conversation_id=conversation.id,
                call_id=root_call_id,
                parent_call_id=None,
                user_id=_U1,
                message_id=None,
                agent_id=seeded.agent_ledger,
            ) as run:
                assert run is not None
                with bind_response_root(root_call_id):
                    manager = ToolManager("MainAgent")
                    manager.register_tool(retrieval.get())
                    context = ExecutionContext(
                        call_id=root_call_id,
                        conversation_id=conversation.id,
                        tenant_id=seeded.tenant,
                        user_id=_U1,
                        conversation_history=[],
                        verbose=True,
                    )
                    context.root_call_id = context.call_id
                    context.active_model = model
                    executor = ToolExecutor(
                        tool_manager=manager, memory_manager=ConversationMemoryManager(), agent_name="MainAgent"
                    )
                    arguments = json.dumps({"query": "calibration", "limit": 20})
                    [
                        event
                        async for event in executor.execute(
                            context=context,
                            tool_calls=[
                                {
                                    "id": call_id,
                                    "type": "function",
                                    "function": {"name": "retrieval", "arguments": arguments},
                                }
                            ],
                        )
                    ]
                    await drain_background_tasks()
                    persisted = await ConversationService.get_execution_response_by_call_id(conversation.id, call_id)
                    assert persisted is not None and persisted.status == "completed", persisted
                    stored = persisted.output_data
                    encoded = json.dumps(stored, ensure_ascii=False, separators=(",", ":"), default=str)
                    assert len(encoded) > MAX_TOOL_EVENT_CONTENT_CHARS
                    assert stored["total_results"] == len(stored["results"]) == 20
                    assert all(len(hit["chunk"]["context_chunks"]) == 2 for hit in stored["results"])

                    live = next(
                        message
                        for message in context.conversation_history
                        if message.get("tool_call_id") == call_id and message.get("role") == "tool"
                    )
                    assert live["content"] == format_tool_response_content(persisted)
                    [fitted] = fit_tool_messages_to_model([live], model=model)
                    budget = tool_result_budget_tokens(model)
                    assert count_tool_message_tokens(fitted, model=model) <= budget

                    runtime = build_tool_runtime_context(
                        call_id=f"page_{uuid.uuid4().hex}",
                        conversation_id=conversation.id,
                        parent_call_id=context.call_id,
                        root_call_id=context.root_call_id,
                        agent_id=seeded.agent_ledger,
                        tenant_id=seeded.tenant,
                        user_id=_U1,
                        result_model=model,
                        result_budget_tokens=budget,
                    )
                    # Every hit and both of its neighbours form one passage of all 60 ledger chunks.
                    page = await get_cached_result(
                        call_id, path="results[0].chunks", offset=59, limit=1, runtime=runtime
                    )
                    assert (page["total_items"], page["items"][0]["chunk_index"]) == (60, 59)
                    await drain_background_tasks()
                    assert await settle_conversation_run(run_id=run.id, status="completed") is None
        finally:
            await drain_background_tasks()
            clear_context()


async def test_kb_resolution_that_outlasts_the_budget_is_a_retrieval_timeout(
    seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when resolving KBs (here blocked on a real table lock held by another session) is not bounded by the
    retrieval budget, or when running out of budget is not reported as a retryable RETRIEVAL_TIMEOUT."""
    budget = 1.0
    monkeypatch.setattr("tools.internal.retrieval.TIMEOUT_CONFIG", TimeoutConfig(search_timeout=budget))
    blocker = await asyncpg.connect(_build_tenant_database_url(seeded.tenant).replace("+asyncpg", "", 1))
    transaction = blocker.transaction()
    await transaction.start()
    await blocker.execute("LOCK TABLE knowledge_bases IN ACCESS EXCLUSIVE MODE")

    async def release_after_the_budget() -> None:
        await asyncio.sleep(budget + 10)
        await transaction.rollback()

    release = asyncio.create_task(release_after_the_budget())
    try:
        started = time.monotonic()
        error = _error(
            await _run(seeded, {"query": _WARRANTY_QUERY, "knowledge_bases": [seeded.kb_a.id]}, agent_id=seeded.agent_x)
        )
        elapsed = time.monotonic() - started
    finally:
        if not release.done():
            release.cancel()
            await transaction.rollback()
        await blocker.close()

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "RETRIEVAL_TIMEOUT",
        True,
        f"Retrieval timed out after {budget} seconds",
    )
    assert budget <= elapsed < budget + 5


async def test_exact_source_preserves_both_kb_and_document_scope(seeded: Seeded) -> None:
    """A copied kb:// locator must exclude competing documents and assigned KBs."""
    from framework.citations.citation_locator import build_kb_document_locator

    document_id = "original/原本"
    async with tenant_context(seeded.tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    "INSERT INTO kb_documents (id, kb_id, document_id, chunk_index, content, chunk_metadata, "
                    "embedding, embedding_model, kb_cache_fingerprint, source_file, s3_key, created_at, updated_at) "
                    "SELECT 'source-copy-' || id, kb_id, :document, chunk_index, content, "
                    "chunk_metadata || jsonb_build_object('document_id', CAST(:document AS text)), "
                    "embedding, embedding_model, kb_cache_fingerprint, source_file, s3_key, created_at, updated_at "
                    "FROM kb_documents WHERE kb_id = :kb"
                ),
                {"kb": seeded.kb_a.id, "document": document_id},
            )
            await session.commit()
    source = build_kb_document_locator(seeded.kb_a.id, document_id)
    broad = _model_view(
        await _run(seeded, {"query": "warranty", "search_type": "keyword", "limit": 20}, agent_id=seeded.agent_z)
    )
    assert len({passage["source"] for passage in broad["results"]}) > 1
    scoped = _model_view(
        await _run(seeded, {"query": "warranty", "search_type": "keyword", "source": source}, agent_id=seeded.agent_z)
    )
    assert {passage["source"] for passage in scoped["results"]} == {source}
    assert any("37-month" in chunk["content"] for passage in scoped["results"] for chunk in passage["chunks"])
    for kb_id in (seeded.kb_b.id, str(uuid.uuid4())):
        error = _error(
            await _run(
                seeded,
                {"query": "warranty", "source": build_kb_document_locator(kb_id, document_id)},
                agent_id=seeded.agent_x,
            )
        )
        assert (error["error_type"], error["retryable"], error["error_message"]) == (
            "NOT_FOUND",
            False,
            "Source is outside the selected readable knowledge bases.",
        )


async def test_omitted_limit_and_search_type_come_from_the_agents_retrieval_settings(seeded: Seeded) -> None:
    """Fails when retrieval ignores the calling agent's kb_retrieval_options for an omitted limit or search type, or
    when the model's own arguments do not override them."""
    async with tenant_context(seeded.tenant):
        agent_id = await _create_agent("retrieval-settings")
        db = await get_database()
        assert await AgentCatalogStore(db).assign_knowledge_base(agent_id, seeded.kb_ledger.id)
        async with get_async_session() as session:
            await session.execute(
                sa.update(Agent)
                .where(Agent.id == agent_id)
                .values(kb_retrieval_options={"limit": 2, "search_type": "keyword"})
            )
            await session.commit()

    def shape(result: dict[str, Any]) -> tuple[str, int, int]:
        metadata = result["search_metadata"]
        return metadata["search_type"], metadata["limit"], result["total_results"]

    configured = _result(await _run(seeded, {"query": "calibration"}, agent_id=agent_id))
    assert shape(configured) == ("keyword", 2, 2)
    chosen = _result(
        await _run(seeded, {"query": "calibration", "limit": 3, "search_type": "hybrid"}, agent_id=agent_id)
    )
    assert shape(chosen) == ("hybrid", 3, 3)


async def test_delegated_automatic_search_uses_the_delegated_agents_retrieval_settings(seeded: Seeded) -> None:
    """Fails when a delegated run's automatic search ignores the delegated agent's limit, or injects nothing."""
    from framework.knowledge.delegated_retrieval import prepare_delegated_knowledge

    async with tenant_context(seeded.tenant):
        set_full_context_fixture(None, seeded.tenant, _U1, agent_id=seeded.agent_w)
        try:
            injected = []
            for limit in (1, 3):
                context = RuntimeContext(
                    memory_enabled=True, retrieval_mode="automatic", knowledge_bases=[seeded.kb_ledger.id]
                )
                await prepare_delegated_knowledge(
                    seeded.agent_ledger, KBRetrievalOptions(limit=limit, search_type="keyword"), "calibration", context
                )
                [block] = context.user_prompt_prefix_blocks
                injected.append(block.count("<result "))
        finally:
            clear_context()
    assert injected == [1, 3]


async def test_delegated_search_warns_when_an_authorized_kb_cannot_be_loaded(
    seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a delegated run drops a readable KB that fails to load without warning, including when the search
    over the KBs that did load then times out."""
    from framework.knowledge import delegated_retrieval

    async with tenant_context(seeded.tenant):
        async with get_async_session() as session:
            config = (
                await session.execute(
                    sa.select(KnowledgeBaseModel.config).where(KnowledgeBaseModel.id == seeded.kb_a.id)
                )
            ).scalar_one()
            broken = KnowledgeBaseModel(
                id=uuid.uuid4(),
                name="Heronfield Broken Index",
                description="unloadable",
                config={key: value for key, value in config.items() if key != "embedding_model"},
                is_public=True,
            )
            session.add(broken)
            await session.commit()
        db = await get_database()
        assert await AgentCatalogStore(db).assign_knowledge_base(seeded.agent_x, str(broken.id))
        set_full_context_fixture(None, seeded.tenant, _U1, agent_id=seeded.agent_w)
        try:
            for timeout_seconds in (10.0, 0.0):
                monkeypatch.setattr(delegated_retrieval, "DELEGATED_SEARCH_TIMEOUT_SECONDS", timeout_seconds)
                context = RuntimeContext(
                    memory_enabled=True, retrieval_mode="automatic", knowledge_bases=[seeded.kb_a.id, str(broken.id)]
                )
                await delegated_retrieval.prepare_delegated_knowledge(
                    seeded.agent_x, KBRetrievalOptions(), _WARRANTY_QUERY, context
                )
                reminders = "".join(context.user_prompt_reminder_blocks)
                assert "Some knowledge bases could not be loaded for this turn." in reminders, timeout_seconds
                assert ("could not be searched" in reminders) is (timeout_seconds == 0.0)
                assert sorted(context.knowledge_bases) == sorted([seeded.kb_a.id, str(broken.id)])
        finally:
            clear_context()


async def test_delegated_resolution_uses_child_assignments_and_preserves_explicit_empty_scope(
    seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    from framework.knowledge.delegated_retrieval import prepare_delegated_knowledge

    monkeypatch.setattr(
        "framework.knowledge.delegated_retrieval.resolve_knowledge_base_records",
        AsyncMock(side_effect=AssertionError("Tool-only delegation must not initialize an unused search runtime")),
    )
    async with tenant_context(seeded.tenant):
        # The ambient parent has no KB assignments. The child owns A, while B is readable but unassigned.
        set_full_context_fixture(None, seeded.tenant, _U1, agent_id=seeded.agent_w)
        try:
            context = RuntimeContext(
                memory_enabled=True, retrieval_mode="tool_calls", knowledge_bases=[seeded.kb_a.id, seeded.kb_b.id]
            )
            await prepare_delegated_knowledge(seeded.agent_x, KBRetrievalOptions(), _WARRANTY_QUERY, context)
            assert context.knowledge_bases == [seeded.kb_a.id]
            assert context.user_prompt_prefix_blocks == []
            empty = RuntimeContext(memory_enabled=True, retrieval_mode="both", knowledge_bases=[])
            await prepare_delegated_knowledge(seeded.agent_x, KBRetrievalOptions(), _WARRANTY_QUERY, empty)
            assert empty.knowledge_bases == []
            assert empty.user_prompt_prefix_blocks == []
        finally:
            clear_context()
