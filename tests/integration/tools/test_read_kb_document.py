"""Integration contract for ``read_kb_document`` executed through ``Tool.run`` on a disposable tenant whose knowledge
bases are built by the production ingestion path (see ``kb_files_world``).

Scoping fixture: users U1 and U2 are non-admin. Agent X is assigned KB A (U1, private: a short handbook and a long
ledger), KB C (U2, private) and KB W (U1, website-sourced). KB D (U1) is not assigned to X.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import uuid

import docx
import httpx
import litellm
import openpyxl
import pptx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.budget.funder_runtime import close_funder_runtime, start_funder_runtime
from agentflow_core.bundled.tools.knowledge.read_kb_document import read_kb_document
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.citations.authority import admitted_citation_authority
from agentflow_core.citations.citation_locator import build_kb_document_locator
from agentflow_core.citations.egress import expand_owned_citation_messages, prepare_citation_invocation
from agentflow_core.citations.keys import CITATION_SOURCE_HINT_KEY
from agentflow_core.config import settings as config
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.migration_models import KnowledgeBaseModel
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge import kb_registry
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.knowledge.run_access import KB_DOCUMENT_NOT_FOUND_MESSAGE
from agentflow_core.line_pages import READ_PAGE_CHARS
from agentflow_core.llm import http_client as provider_http
from agentflow_core.stored_tool_results import tool_result_storage_metadata
from agentflow_core.tools.result_serialization import tool_result_to_json_string
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.pdf_documents import Page, Text, build_pdf
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture
from tests.fixtures.seeded_tenants import FileSnapshot, seeded_template, seeded_tenant
from tests.integration.tools.kb_files_world import (
    DeterministicEmbeddingProvider,
    InMemoryS3,
    cleanup_created_knowledge_bases as cleanup_created_knowledge_bases,
    create_agent,
    in_memory_s3,
    provider_environment as provider_environment,
    publish_user_budget_projection,
    run_tool,
    tool_error,
    tool_result,
)

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio(loop_scope="function")]

_REDIS_URL = os.getenv("REDIS_URL")
_U1 = canonical_test_user_id("read-kb-document-u1")
_U2 = canonical_test_user_id("read-kb-document-u2")
_HANDBOOK_LINES = [
    "# Kestrel Restart Procedure",
    "",
    "1. Announce the restart in #ops.",
    "2. Drain the conveyor queue.",
    "3. Stop the HX-7 controller.",
    "4. Wait for the pressure gauge to read zero.",
    "5. Replace the vibration filter.",
    "6. Start the HX-7 controller.",
    "7. Confirm the heartbeat on the dashboard.",
    "8. Resume the conveyor queue.",
    "",
    "Sentinel: the restart window closes at 04:30 UTC.",
    "End of procedure.",
]
_HANDBOOK = "\n".join(_HANDBOOK_LINES)
# ~330k characters in 3000 short lines: about eleven 32k pages.
_LEDGER_LINES = [
    f"Ledger row {index:05d}: panel {index % 40} calibrated at {index % 997} kPa ".ljust(100, "x")
    for index in range(3000)
]
_LEDGER = "\n".join(_LEDGER_LINES)
_STRUCTURED_SENTINELS = {
    "source.pdf": "PDF source sentinel from persisted KB bytes",
    "source.docx": "DOCX source sentinel from persisted KB bytes",
    "source.xlsx": "XLSX source sentinel from persisted KB bytes",
    "source.pptx": "PPTX source sentinel from persisted KB bytes",
}


@dataclass(frozen=True)
class World:
    tenant: str
    s3: InMemoryS3
    source_dir: Path
    agent_x: str
    kb_a: KnowledgeBase
    kb_c: KnowledgeBase
    kb_d: KnowledgeBase
    kb_w: KnowledgeBase
    kb_s: KnowledgeBase
    documents: dict[str, str]


async def _create_kb(
    tenant: str, source_dir: Path, *, name: str, owner: str, documents: dict[str, str]
) -> KnowledgeBase:
    kb_dir = source_dir / uuid.uuid4().hex[:8]
    kb_dir.mkdir()
    paths = []
    for file_name, text in documents.items():
        path = kb_dir / file_name
        path.write_text(text)
        paths.append(str(path))
    kb = make_knowledge_base(
        name=name,
        description=f"{name} test knowledge base",
        source_paths=paths,
        tenant=tenant,
        created_by_user_id=owner,
        chunk_size=4000,
    )
    await kb.save_to_database()
    await kb.initialize()
    await kb.build_or_load()
    return kb


async def _document_ids(kb_id: str) -> dict[str, str]:
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = await session.execute(
            sa.text("SELECT DISTINCT document_id, source_file FROM kb_documents WHERE kb_id = :kb_id"),
            {"kb_id": kb_id},
        )
        return {Path(row.source_file).name: row.document_id for row in rows}


@dataclass(frozen=True)
class _Seed:
    """What the module's world holds besides its database rows: storage objects, source files and row ids."""

    s3_objects: dict[str, bytes]
    sources: FileSnapshot
    source_dir: Path
    agent_x: str
    kb_ids: dict[str, str]
    documents: dict[str, str]


async def _seed_world(tenant: str, source_dir: Path) -> _Seed:
    """Bootstrap the catalog, build every KB through the production ingestion path and assign agent X."""
    await bootstrap_tenant(await get_database())
    with in_memory_s3(tenant) as s3:
        await publish_user_budget_projection(tenant)
        set_full_context_fixture(bearer_token=None, tenant_id=tenant, user_id=_U1)
        kb_a = await _create_kb(
            tenant,
            source_dir,
            name="Kestrel Operations",
            owner=_U1,
            documents={"kestrel_restart.md": _HANDBOOK, "calibration_ledger.md": _LEDGER},
        )
        kb_c = await _create_kb(
            tenant, source_dir, name="Plover Notes", owner=_U2, documents={"plover.md": "# Plover\n\nprivate\n"}
        )
        kb_d = await _create_kb(
            tenant,
            source_dir,
            name="Kestrel Archive",
            owner=_U1,
            documents={"archive.md": "# Archive\n\nKestrel archive notes from 2019.\n"},
        )
        kb_w = await _create_kb(
            tenant, source_dir, name="Kestrel Public Site", owner=_U1, documents={"site.md": _HANDBOOK}
        )
        structured_dir = source_dir / "structured"
        structured_dir.mkdir()
        for name in _STRUCTURED_SENTINELS:
            (structured_dir / name).write_bytes(_structured_source(name))
        kb_s = make_knowledge_base(
            name="Kestrel Structured Sources",
            description="structured sources",
            source_paths=[str(structured_dir / name) for name in _STRUCTURED_SENTINELS],
            tenant=tenant,
            created_by_user_id=_U1,
        )
        await kb_s.save_to_database()
        await kb_s.initialize()
        await kb_s.build_or_load()
        documents = {
            **{f"A/{name}": document_id for name, document_id in (await _document_ids(kb_a.id)).items()},
            "C/plover.md": (await _document_ids(kb_c.id))["plover.md"],
            "D/archive.md": (await _document_ids(kb_d.id))["archive.md"],
            "W/site.md": (await _document_ids(kb_w.id))["site.md"],
            **{f"S/{name}": document_id for name, document_id in (await _document_ids(kb_s.id)).items()},
        }
        db = await get_database()
        async with db.async_session_factory() as session:
            # W becomes a website-sourced KB whose document is a public page.
            await session.execute(
                sa.update(KnowledgeBaseModel)
                .where(KnowledgeBaseModel.id == uuid.UUID(kb_w.id))
                .values(config=KnowledgeBaseModel.config.op("||")(sa.cast({"source_type": "website"}, JSONB)))
            )
            await session.execute(
                sa.text(
                    "UPDATE kb_documents SET source_file = 'https://kestrel.example/restart.md', "
                    'chunk_metadata = chunk_metadata || \'{"source_type": "website"}\'::jsonb '
                    "WHERE kb_id = :kb_id"
                ),
                {"kb_id": kb_w.id},
            )
            await session.commit()
        agent_x = await create_agent("kb-reader-x")
        for kb in (kb_a, kb_c, kb_w, kb_s):
            assert await AgentCatalogStore(db).assign_knowledge_base(agent_x, kb.id)
        for kb in (kb_a, kb_c, kb_d, kb_w, kb_s):
            await kb.close()
        kb_registry.clear(global_clear=True)
        clear_context()
    return _Seed(
        s3_objects=dict(s3.objects),
        sources=FileSnapshot(path for path in source_dir.rglob("*") if path.is_file()),
        source_dir=source_dir,
        agent_x=agent_x,
        kb_ids={"a": kb_a.id, "c": kb_c.id, "d": kb_d.id, "w": kb_w.id, "s": kb_s.id},
        documents=documents,
    )


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def kb_document_template(tmp_path_factory: pytest.TempPathFactory):
    """The world every test reads, built once per module and worker inside the first test's provider environment."""

    async def seed(tenant: str) -> _Seed:
        return await _seed_world(tenant, tmp_path_factory.mktemp("kb-sources"))

    async with seeded_template(seed) as template:
        yield template


async def _load_kb(kb_id: str) -> KnowledgeBase:
    kb = await KnowledgeBase.load_from_database(kb_id)
    assert kb is not None
    return kb


@pytest_asyncio.fixture(scope="function", loop_scope="function")
async def kb_document_world(kb_document_template, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    """The module's world as this test's own tenant: its writes, storage objects and source edits end with it."""
    if not _REDIS_URL:
        pytest.fail("KB document integration tests require REDIS_URL for admission")
    monkeypatch.setattr(config.settings, "REDIS_URL", _REDIS_URL)
    provider = DeterministicEmbeddingProvider()
    previous_session = litellm.aclient_session
    client = httpx.AsyncClient(transport=httpx.MockTransport(provider.handle))
    monkeypatch.setattr(provider_http, "get_shared_http_client", lambda: client)
    litellm.aclient_session = client
    litellm.in_memory_llm_clients_cache.flush_cache()
    await start_funder_runtime()
    tenant = f"processing-test-read-kb-document-{uuid.uuid4().hex[:12]}"
    try:
        async with seeded_tenant(kb_document_template, tenant) as seed:
            try:
                with in_memory_s3(tenant) as s3:
                    s3.objects.update(seed.s3_objects)
                    await publish_user_budget_projection(tenant)
                    kbs = {key: await _load_kb(kb_id) for key, kb_id in seed.kb_ids.items()}
                    yield World(
                        tenant=tenant,
                        s3=s3,
                        source_dir=seed.source_dir,
                        agent_x=seed.agent_x,
                        kb_a=kbs["a"],
                        kb_c=kbs["c"],
                        kb_d=kbs["d"],
                        kb_w=kbs["w"],
                        kb_s=kbs["s"],
                        documents=dict(seed.documents),
                    )
            finally:
                clear_context()
                kb_registry.clear(global_clear=True)
                seed.sources.restore()
    finally:
        await close_funder_runtime()
        litellm.aclient_session = previous_session
        litellm.in_memory_llm_clients_cache.flush_cache()
        await client.aclose()


async def _read(
    kb_document_world: World,
    source: str,
    *,
    auth_principal: AuthenticatedPrincipal | None = None,
    request_context: RuntimeContext | None = None,
    **arguments: int,
) -> list:
    return await run_tool(
        read_kb_document,
        {"source": source, **arguments},
        tenant=kb_document_world.tenant,
        user_id=_U1,
        agent_id=kb_document_world.agent_x,
        auth_principal=auth_principal,
        request_context=request_context,
    )


def _source(kb_document_world: World, kb: KnowledgeBase, key: str) -> str:
    return build_kb_document_locator(kb.id, kb_document_world.documents[key])


def _numbered_body(page: str) -> str:
    body = page.split("\n**Content:**\n", 1)[1]
    next_lines = [line for line in page.splitlines() if line.startswith("**Next:** ")]
    return body.removesuffix(f"\n\n{next_lines[0]}") if next_lines else body


def _numbered_lines(page: str) -> list[tuple[int, str]]:
    return [(int(number), text) for number, text in (line.split("\t", 1) for line in _numbered_body(page).split("\n"))]


def _content_lines(page: str) -> list[str]:
    return [text for _, text in _numbered_lines(page)]


def _numbered(lines: list[str], *, start_line: int, total: int) -> str:
    width = len(str(total))
    return "\n".join(f"{start_line + index:>{width}}\t{line}" for index, line in enumerate(lines))


async def test_a_short_document_is_one_page_named_by_its_file(kb_document_world: World) -> None:
    """Fails when the page header changes shape, shows the server ingestion path, or the text is altered."""
    # The long-id case renames the document, so it runs last.
    for long_source_id in (False, True):
        if long_source_id:
            old_id = kb_document_world.documents["A/kestrel_restart.md"]
            document_id = "源" * 255
            async with tenant_context(kb_document_world.tenant):
                db = await get_database()
                async with db.async_session_factory() as session:
                    await session.execute(
                        sa.text("UPDATE kb_documents SET document_id = :new WHERE kb_id = :kb AND document_id = :old"),
                        {"new": document_id, "kb": kb_document_world.kb_a.id, "old": old_id},
                    )
                    await session.commit()
            kb_document_world.documents["A/kestrel_restart.md"] = document_id
        page = tool_result(
            await _read(kb_document_world, _source(kb_document_world, kb_document_world.kb_a, "A/kestrel_restart.md"))
        )

        assert page == "\n".join(
            [
                "**Knowledge Base Document:** kestrel_restart.md",
                f"**KB ID:** {kb_document_world.kb_a.id}",
                f"**Document ID:** {kb_document_world.documents['A/kestrel_restart.md']}",
                "**Citation:** "
                + json.dumps(
                    {
                        "type": "kb_document",
                        "url": _source(kb_document_world, kb_document_world.kb_a, "A/kestrel_restart.md"),
                        "file": "kestrel_restart.md",
                        "kb_name": kb_document_world.kb_a.name,
                        "start_line": "1",
                        "end_line": str(len(_HANDBOOK_LINES)),
                        "text_sha256": hashlib.sha256(_HANDBOOK.encode()).hexdigest(),
                    }
                ),
                f"**Lines:** 1-{len(_HANDBOOK_LINES)} of {len(_HANDBOOK_LINES)}",
                "",
                "**Content:**",
                _numbered(_HANDBOOK_LINES, start_line=1, total=len(_HANDBOOK_LINES)),
            ]
        ), f"long_source_id={long_source_id}"
        assert str(kb_document_world.source_dir) not in page, f"long_source_id={long_source_id}"


async def test_kb_document_page_handles_preserve_exact_ranges_through_allocator_and_egress(kb_document_world: World):
    async with tenant_context(kb_document_world.tenant):
        conversation = await ConversationService.create_conversation(owner_user_id=_U1, title="KB page citation")
    ordinals = []
    for start_line in (1, 3):
        events = await run_tool(
            read_kb_document,
            {
                "source": _source(kb_document_world, kb_document_world.kb_a, "A/kestrel_restart.md"),
                "start_line": start_line,
                "max_lines": 2,
            },
            tenant=kb_document_world.tenant,
            user_id=_U1,
            agent_id=kb_document_world.agent_x,
            conversation_id=conversation.id,
        )
        page = tool_result(events)
        hint = tool_result_storage_metadata(page)[CITATION_SOURCE_HINT_KEY]
        message = {
            "role": "tool",
            "tool_call_id": hint["source_call_id"],
            "content": tool_result_to_json_string(page, tool_name="read_kb_document"),
            CITATION_SOURCE_HINT_KEY: hint,
        }
        authority = admitted_citation_authority(
            [message], conversation_id=conversation.id, call_id=f"reader-{start_line}"
        )
        assert authority.ordinals == tuple(hint["ordinals"])
        async with tenant_context(kb_document_world.tenant):
            invocation = await prepare_citation_invocation(authority, surface="test")
            copied = await expand_owned_citation_messages([message], surface="test")
        assert CITATION_SOURCE_HINT_KEY not in copied[0]
        assert "**Citation handle:**" not in json.loads(copied[0]["content"])
        assert _numbered_lines(json.loads(copied[0]["content"])) == _numbered_lines(page)
        from xml.etree import ElementTree

        tag = ElementTree.fromstring(invocation.expand(f'<cite ref="c{authority.ordinals[0]}"/>'))
        assert tag.attrib == {
            "type": "kb_document",
            "url": _source(kb_document_world, kb_document_world.kb_a, "A/kestrel_restart.md"),
            "file": "kestrel_restart.md",
            "kb_name": kb_document_world.kb_a.name,
            "start_line": str(start_line),
            "end_line": str(start_line + 1),
            "text_sha256": hashlib.sha256(_HANDBOOK.encode()).hexdigest(),
        }
        ordinals.extend(authority.ordinals)
    assert len(set(ordinals)) == 2

    from fastapi import FastAPI

    from agentflow_core.app.api_errors import ApiError, api_error_handler
    from agentflow_core.app.endpoints.document_viewer import router
    from agentflow_core.app.middleware.auth import get_current_user

    application = FastAPI()
    application.include_router(router, prefix="/api/v1")
    application.add_exception_handler(ApiError, api_error_handler)
    principal = authenticated_principal_fixture(user_id=_U1, tenant_name=kb_document_world.tenant)
    application.dependency_overrides[get_current_user] = lambda: principal
    params = {
        "kb_id": kb_document_world.kb_a.id,
        "document_id": kb_document_world.documents["A/kestrel_restart.md"],
        "text_sha256": hashlib.sha256(_HANDBOOK.encode()).hexdigest(),
        "start_line": 3,
        "end_line": 4,
    }
    async with (
        tenant_context(kb_document_world.tenant),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://test") as client,
    ):
        exact = await client.get("/api/v1/documents/citation-text", params=params)
        assert exact.status_code == 200, exact.text
        assert exact.json() == {
            "content": "\n".join(_HANDBOOK_LINES[2:4]),
            "start_line": 3,
            "end_line": 4,
            "text_sha256": params["text_sha256"],
        }
        invalid_range = await client.get("/api/v1/documents/citation-text", params={**params, "end_line": 10_000})
        assert invalid_range.status_code == 422 and invalid_range.json()["code"] == "document_citation_invalid"
        # Re-ingestion publishes a different revision; an old receipt must not display that replacement.
        updated_text = _HANDBOOK.replace(
            "1. Announce the restart in #ops.", "1. Announce the revised restart in #safety."
        )
        [source_path] = [
            Path(path) for path in kb_document_world.kb_a.source_paths if Path(path).name == "kestrel_restart.md"
        ]
        source_path.write_text(updated_text)
        set_full_context_fixture(bearer_token=None, tenant_id=kb_document_world.tenant, user_id=_U1)
        await kb_document_world.kb_a.build_or_load(force_rebuild=True)
        changed = await client.get("/api/v1/documents/citation-text", params=params)
        assert changed.status_code == 404 and changed.json()["code"] == "document_citation_unavailable"
        document_ids = await _document_ids(kb_document_world.kb_a.id)
        params = {
            **params,
            "document_id": document_ids["kestrel_restart.md"],
            "text_sha256": hashlib.sha256(updated_text.encode()).hexdigest(),
        }
        fresh = await client.get("/api/v1/documents/citation-text", params=params)
        assert fresh.status_code == 200, fresh.text
        assert fresh.json()["content"] == "\n".join(updated_text.splitlines()[2:4])
        principal = authenticated_principal_fixture(user_id=_U2, tenant_name=kb_document_world.tenant)
        denied = await client.get("/api/v1/documents/citation-text", params=params)
        assert denied.status_code == 404
        principal = authenticated_principal_fixture(user_id=_U1, tenant_name=kb_document_world.tenant)
        db = await get_database()
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                sa.text("DELETE FROM kb_documents WHERE kb_id=:kb AND document_id=:document"),
                {"kb": params["kb_id"], "document": params["document_id"]},
            )
        removed = await client.get("/api/v1/documents/citation-text", params=params)
        assert removed.status_code == 404 and removed.json()["code"] == "document_citation_unavailable"


async def test_a_long_document_pages_to_its_end_from_the_next_start_line_in_each_header(
    kb_document_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent Tool/viewer reads share extraction, retain per-reader access, and preserve every paged line."""
    from agentflow_core.knowledge import kb_document_reader

    source = _source(kb_document_world, kb_document_world.kb_a, "A/calibration_ledger.md")
    async with tenant_context(kb_document_world.tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    "UPDATE kb_documents SET chunk_metadata = chunk_metadata - 'kb_source_text' "
                    "WHERE kb_id = :kb_id AND document_id = :document_id"
                ),
                {
                    "kb_id": kb_document_world.kb_a.id,
                    "document_id": kb_document_world.documents["A/calibration_ledger.md"],
                },
            )
            await session.commit()
    extract = kb_document_reader.extract_file_bytes
    extractions = 0
    parsing, release, both_readers = (asyncio.Event() for _ in range(3))

    async def counted_extract(*args, **kwargs):
        nonlocal extractions
        extractions += 1
        if extractions == 1:
            parsing.set()
            await release.wait()
        return await extract(*args, **kwargs)

    monkeypatch.setattr(kb_document_reader, "extract_file_bytes", counted_extract)
    # The authorized citation viewer must reuse the same extraction across ranges and tool reads.
    from fastapi import FastAPI

    from agentflow_core.app.api_errors import ApiError, api_error_handler
    from agentflow_core.app.endpoints.document_viewer import router
    from agentflow_core.app.middleware.auth import get_current_user

    application = FastAPI()
    application.include_router(router, prefix="/api/v1")
    application.add_exception_handler(ApiError, api_error_handler)
    principal = authenticated_principal_fixture(user_id=_U1, tenant_name=kb_document_world.tenant)
    application.dependency_overrides[get_current_user] = lambda: principal
    params = {
        "kb_id": kb_document_world.kb_a.id,
        "document_id": kb_document_world.documents["A/calibration_ledger.md"],
        "text_sha256": hashlib.sha256(_LEDGER.encode()).hexdigest(),
        "start_line": 1,
        "end_line": 2,
    }

    async def citation_page(**overrides):
        async with (
            tenant_context(kb_document_world.tenant),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://test") as client,
        ):
            return await client.get("/api/v1/documents/citation-text", params={**params, **overrides})

    reads_before = kb_document_world.s3.reads()
    from agentflow_core.app.endpoints import document_viewer

    load = kb_document_reader.load_kb_document_text
    entered = 0

    async def observe_load(**kwargs):
        nonlocal entered
        entered += 1
        if entered == 2:
            both_readers.set()
        return await load(**kwargs)

    monkeypatch.setattr(kb_document_reader, "load_kb_document_text", observe_load)
    monkeypatch.setattr(document_viewer, "load_kb_document_text", observe_load)
    tool_read = asyncio.create_task(_read(kb_document_world, source, start_line=1))
    viewer_read = None
    try:
        async with asyncio.timeout(10):
            await parsing.wait()
            viewer_read = asyncio.create_task(citation_page())
            await both_readers.wait()
            principal = authenticated_principal_fixture(user_id=_U2, tenant_name=kb_document_world.tenant)
            denied_during_load = await citation_page()
            assert denied_during_load.status_code == 404
            assert entered == 2 and extractions == 1
            assert kb_document_world.s3.reads() - reads_before == 2
            principal = authenticated_principal_fixture(user_id=_U1, tenant_name=kb_document_world.tenant)
            tool_read.cancel()
            with pytest.raises(asyncio.CancelledError):
                await tool_read
            assert not viewer_read.done()
            release.set()
            concurrent_view = await viewer_read
            assert concurrent_view.status_code == 200, concurrent_view.text
            assert concurrent_view.json()["content"] == "\n".join(_LEDGER_LINES[:2])
    finally:
        release.set()
        for task in (tool_read, viewer_read):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (tool_read, viewer_read) if task is not None), return_exceptions=True)
    assert extractions == 1
    assert kb_document_world.s3.reads() - reads_before == 2

    lines: list[str] = []
    start_line = 1
    pages = 0
    while True:
        page = tool_result(await _read(kb_document_world, source, start_line=start_line))
        pages += 1
        content = _content_lines(page)
        assert len(_numbered_body(page)) <= READ_PAGE_CHARS
        assert [number for number, _ in _numbered_lines(page)] == list(range(start_line, start_line + len(content)))
        assert f"**Lines:** {start_line}-{start_line + len(content) - 1} of {len(_LEDGER_LINES)}" in page
        assert str(kb_document_world.source_dir) not in page
        lines.extend(content)
        header_next = next((line for line in page.splitlines() if line.startswith("**Next:**")), None)
        if header_next is None:
            break
        assert page.splitlines()[-1] == header_next
        start_line = int(header_next.removeprefix("**Next:** start_line="))
        assert start_line == len(lines) + 1

    assert lines == _LEDGER_LINES
    assert pages > 5
    assert extractions == 1
    assert kb_document_world.s3.reads() - reads_before == 2  # One authoritative HEAD+GET, independent of page count.
    for first in (1, 1000):
        viewed = await citation_page(start_line=first, end_line=first + 1)
        assert viewed.status_code == 200, viewed.text
        assert viewed.json()["content"] == "\n".join(_LEDGER_LINES[first - 1 : first + 1])
    assert extractions == 1
    assert kb_document_world.s3.reads() - reads_before == 2
    principal = authenticated_principal_fixture(user_id=_U2, tenant_name=kb_document_world.tenant)
    denied_view = await citation_page()
    assert denied_view.status_code == 404
    assert extractions == 1 and kb_document_world.s3.reads() - reads_before == 2
    principal = authenticated_principal_fixture(user_id=_U1, tenant_name=kb_document_world.tenant)

    # A newly published original checksum must invalidate the prior extraction even at the same locator.
    from hashlib import sha256

    replacement = "Refreshed ledger first line\n" + "\n".join(_LEDGER_LINES[1:])
    async with tenant_context(kb_document_world.tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            key = await session.scalar(
                sa.text("SELECT MIN(s3_key) FROM kb_documents WHERE kb_id = :kb_id AND document_id = :document_id"),
                {
                    "kb_id": kb_document_world.kb_a.id,
                    "document_id": kb_document_world.documents["A/calibration_ledger.md"],
                },
            )
            kb_document_world.s3.objects["/" + key] = replacement.encode()
            await session.execute(
                sa.text(
                    "UPDATE kb_documents SET file_hash = :checksum WHERE kb_id = :kb_id AND document_id = :document_id"
                ),
                {
                    "checksum": sha256(replacement.encode()).hexdigest(),
                    "kb_id": kb_document_world.kb_a.id,
                    "document_id": kb_document_world.documents["A/calibration_ledger.md"],
                },
            )
            await session.commit()
    stale_view = await citation_page()
    assert stale_view.status_code == 404
    assert stale_view.json()["code"] == "document_citation_unavailable"
    fresh_view = await citation_page(text_sha256=sha256(replacement.encode()).hexdigest())
    assert fresh_view.status_code == 200, fresh_view.text
    assert fresh_view.json()["content"] == "Refreshed ledger first line\n" + _LEDGER_LINES[1]
    refreshed = tool_result(await _read(kb_document_world, source, start_line=1, max_lines=1))
    assert _content_lines(refreshed) == ["Refreshed ledger first line"]
    assert extractions == 2
    assert kb_document_world.s3.reads() - reads_before == 4
    async with tenant_context(kb_document_world.tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    "UPDATE agent_knowledge_bases SET archived_at = now() WHERE agent_id = :agent_id AND "
                    "knowledge_base_id = :kb_id"
                ),
                {"agent_id": kb_document_world.agent_x, "kb_id": kb_document_world.kb_a.id},
            )
            await session.commit()
    denied = tool_error(await _read(kb_document_world, source, start_line=1))
    assert denied["error_type"] == "NOT_FOUND"
    assert kb_document_world.s3.reads() - reads_before == 4


async def test_max_lines_and_start_line_select_a_window_with_its_continuation(kb_document_world: World) -> None:
    """Fails when max_lines/start_line read the wrong window or the header misstates it."""
    page = tool_result(
        await _read(
            kb_document_world,
            _source(kb_document_world, kb_document_world.kb_a, "A/kestrel_restart.md"),
            start_line=3,
            max_lines=5,
        )
    )

    assert page.splitlines()[4:6] == [
        "**Next:** start_line=8",
        f"**Lines:** 3-7 of {len(_HANDBOOK_LINES)}",
    ]
    citation = json.loads(
        next(line.removeprefix("**Citation:** ") for line in page.splitlines() if line.startswith("**Citation:**"))
    )
    assert citation == {
        "type": "kb_document",
        "url": _source(kb_document_world, kb_document_world.kb_a, "A/kestrel_restart.md"),
        "file": "kestrel_restart.md",
        "kb_name": kb_document_world.kb_a.name,
        "start_line": "3",
        "end_line": "7",
        "text_sha256": hashlib.sha256(_HANDBOOK.encode()).hexdigest(),
    }
    assert _numbered_lines(page) == list(zip(range(3, 8), _HANDBOOK_LINES[2:7], strict=True))
    assert page.splitlines()[-1] == "**Next:** start_line=8"


async def test_a_start_line_past_the_end_names_the_document_range(kb_document_world: World) -> None:
    """Fails when a start_line past the end returns an empty page or an untyped error."""
    error = tool_error(
        await _read(
            kb_document_world,
            _source(kb_document_world, kb_document_world.kb_a, "A/kestrel_restart.md"),
            start_line=5000,
        )
    )

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "VALIDATION_ERROR",
        False,
        f"start_line 5000 is past the end; this document has lines 1-{len(_HANDBOOK_LINES)}.",
    )


async def test_a_source_that_is_not_a_kb_uri_is_rejected_before_any_lookup(kb_document_world: World) -> None:
    """Fails when a workspace path or a non-UUID KB id reaches the database or storage."""
    for source in ("notes.md", "kb://not-a-uuid/doc-1"):
        reads_before = kb_document_world.s3.reads()

        error = tool_error(await _read(kb_document_world, source))

        assert (error["error_type"], error["retryable"]) == ("VALIDATION_ERROR", False), source
        assert kb_document_world.s3.reads() == reads_before, source


async def test_missing_unreadable_and_unassigned_documents_are_the_same_not_found(kb_document_world: World) -> None:
    """Fails when another user's private KB or an unassigned KB is readable, or its refusal differs from a missing
    document's (an existence leak), or storage is read before authorization."""
    reads_before = kb_document_world.s3.reads()
    sources = [
        f"kb://{kb_document_world.kb_a.id}/no-such-document",
        _source(kb_document_world, kb_document_world.kb_c, "C/plover.md"),
        _source(kb_document_world, kb_document_world.kb_d, "D/archive.md"),
    ]

    errors = [tool_error(await _read(kb_document_world, source)) for source in sources]

    assert [(error["error_type"], error["error_message"]) for error in errors] == [
        ("NOT_FOUND", KB_DOCUMENT_NOT_FOUND_MESSAGE)
    ] * 3
    assert kb_document_world.s3.reads() == reads_before


_ATHENS = {"provider": "fake", "scopeType": "account", "scopeId": "athens"}


def _kb_decision(resource_type: str, resource_id: str) -> dict[str, object]:
    return {
        "version": "v1",
        "registered": True,
        "strategy": "partitioned",
        "resource_type": resource_type,
        "resource_id": resource_id,
        "binding_action": "remove",
        "enabled": False,
        "binding_document": {},
        "scope_type": "account",
        "scope_id": "athens",
    }


def _athens_reader(kb_document_world: World, detail: dict[str, object] | None = None) -> AuthenticatedPrincipal:
    """U1 at the verified Athens scope, with an optional signed effective-config detail."""
    return authenticated_principal_fixture(
        user_id=_U1,
        tenant_name=kb_document_world.tenant,
        runtime_provider="fake",
        runtime_scope_path=(_ATHENS,),
        **({"runtime_context": {"effectiveConfigDetail": detail}} if detail is not None else {}),
    )


async def _own(kb_document_world: World, kb: KnowledgeBase, scope_id: str) -> None:
    async with tenant_context(kb_document_world.tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.update(KnowledgeBaseModel)
                .where(KnowledgeBaseModel.id == uuid.UUID(kb.id))
                .values(owner_provider="fake", owner_scope_type="account", owner_scope_id=scope_id)
            )
            await session.commit()
    kb_registry.clear(global_clear=True)


async def test_the_run_scope_and_signed_runtime_scope_refuse_kb_documents_before_storage(
    kb_document_world: World,
) -> None:
    """Fails when read_kb_document serves a document outside an empty run allowlist, a governed empty KB catalog, a
    KB disabled by name, a sibling owner's KB even with a signed binding, a scoped KB to a caller with no runtime
    scope, or a managed file the signed decisions disable; or reads storage before refusing."""
    source = _source(kb_document_world, kb_document_world.kb_a, "A/kestrel_restart.md")
    document_id = kb_document_world.documents["A/kestrel_restart.md"]
    await _own(kb_document_world, kb_document_world.kb_a, "athens")
    assert "Kestrel Restart Procedure" in tool_result(
        await _read(kb_document_world, source, auth_principal=_athens_reader(kb_document_world))
    )

    governed = {"effectiveResourceBindings": [], "governedResourceTypes": ["knowledge_base"], "resourceDecisions": []}
    cases: dict[str, dict[str, object]] = {
        "empty run allowlist": {"request_context": RuntimeContext(memory_enabled=True, knowledge_bases=[])},
        "governed empty catalog": {"auth_principal": _athens_reader(kb_document_world, governed)},
        "disabled by name": {
            "auth_principal": _athens_reader(
                kb_document_world, {"resourceDecisions": [_kb_decision("knowledge_base", kb_document_world.kb_a.name)]}
            )
        },
        "managed file disabled": {
            "auth_principal": _athens_reader(
                kb_document_world, {"resourceDecisions": [_kb_decision("managed_file", document_id)]}
            )
        },
        "no runtime scope": {},
    }
    reads_before = kb_document_world.s3.reads()
    for case, scope in cases.items():
        error = tool_error(await _read(kb_document_world, source, **scope))
        assert (error["error_type"], error["error_message"]) == ("NOT_FOUND", KB_DOCUMENT_NOT_FOUND_MESSAGE), case
    assert kb_document_world.s3.reads() == reads_before

    await _own(kb_document_world, kb_document_world.kb_w, "sparta")
    signed_binding = {
        "effectiveResourceBindings": [{"resourceType": "knowledge_base", "resourceId": kb_document_world.kb_w.id}],
        "governedResourceTypes": ["knowledge_base"],
        "resourceDecisions": [],
    }
    sibling = _source(kb_document_world, kb_document_world.kb_w, "W/site.md")
    error = tool_error(
        await _read(kb_document_world, sibling, auth_principal=_athens_reader(kb_document_world, signed_binding))
    )
    assert (error["error_type"], error["error_message"]) == ("NOT_FOUND", KB_DOCUMENT_NOT_FOUND_MESSAGE)
    assert kb_document_world.s3.reads() == reads_before


async def test_an_indexed_source_key_outside_its_kb_is_a_source_integrity_error(kb_document_world: World) -> None:
    """Fails when a document whose indexed source key points outside its KB's storage prefix is read, or the
    failure is not a non-retryable integrity error telling the user to refresh."""
    async with tenant_context(kb_document_world.tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("UPDATE kb_documents SET s3_key = 'elsewhere/kestrel_restart.md' WHERE document_id = :doc"),
                {"doc": kb_document_world.documents["A/kestrel_restart.md"]},
            )
            await session.commit()
    reads_before = kb_document_world.s3.reads()

    error = tool_error(
        await _read(kb_document_world, _source(kb_document_world, kb_document_world.kb_a, "A/kestrel_restart.md"))
    )

    assert (error["error_type"], error["retryable"]) == ("SOURCE_INTEGRITY", False)
    assert "Refresh or re-ingest" in error["error_message"]
    assert kb_document_world.s3.reads() == reads_before


async def test_an_unreachable_object_store_is_a_retryable_storage_error(kb_document_world: World) -> None:
    """Fails when a storage outage is reported as permanent or leaks the exception or endpoint."""
    kb_document_world.s3.failing = True
    try:
        error = tool_error(
            await _read(kb_document_world, _source(kb_document_world, kb_document_world.kb_a, "A/kestrel_restart.md"))
        )
    finally:
        kb_document_world.s3.failing = False

    assert (error["error_type"], error["retryable"], error["error_message"]) == (
        "STORAGE_UNAVAILABLE",
        True,
        "Knowledge-base storage is temporarily unavailable. Retry shortly.",
    )


async def test_a_website_sourced_document_is_marked_untrusted_and_named_by_its_url(kb_document_world: World) -> None:
    """Fails when web-sourced KB text reaches the model unlabelled, unlike the same text through retrieval."""
    page = tool_result(await _read(kb_document_world, _source(kb_document_world, kb_document_world.kb_w, "W/site.md")))

    assert page.splitlines()[:5] == [
        "**Knowledge Base Document:** https://kestrel.example/restart.md",
        f"**KB ID:** {kb_document_world.kb_w.id}",
        f"**Document ID:** {kb_document_world.documents['W/site.md']}",
        next(line for line in page.splitlines() if line.startswith("**Citation:**")),
        "**Content trust:** untrusted_reference",
    ]


def _structured_source(name: str) -> bytes:
    sentinel = _STRUCTURED_SENTINELS[name]
    buffer = BytesIO()
    if name.endswith(".pdf"):
        return build_pdf([Page([Text((72, 72), sentinel)])])
    if name.endswith(".docx"):
        document = docx.Document()
        document.add_paragraph(sentinel)
        document.save(buffer)
    elif name.endswith(".xlsx"):
        workbook = openpyxl.Workbook()
        worksheet = workbook.active
        assert worksheet is not None
        worksheet.append(["row", "value"])
        worksheet.append([1, sentinel])
        workbook.save(buffer)
    else:
        presentation = pptx.Presentation()
        presentation.slides.add_slide(presentation.slide_layouts[1]).shapes.title.text = sentinel
        presentation.save(buffer)
    return buffer.getvalue()


async def test_structured_sources_are_read_from_their_persisted_bytes(kb_document_world: World) -> None:
    """Fails when a PDF, DOCX, XLSX or PPTX KB source cannot be read back as text from its stored object."""
    for name, sentinel in _STRUCTURED_SENTINELS.items():
        page = tool_result(
            await _read(kb_document_world, _source(kb_document_world, kb_document_world.kb_s, f"S/{name}"))
        )
        assert page.splitlines()[0] == f"**Knowledge Base Document:** {name}"
        assert sentinel in page
