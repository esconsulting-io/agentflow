"""Integration contract for ``view_file`` on a disposable tenant: production ingestion, storage, access policy, tool
and dispatch-time image projection, with S3 served in memory at the botocore boundary (see ``kb_files_world``) and
the provider HTTP transport stubbed; deck preparation replaces only the LibreOffice and Tesseract processes.

Scoping fixture: user U1 owns a conversation with a two-page PDF, a PNG chart, a text note and a two-slide deck;
user U2 owns nothing there. A knowledge base assigned to agent X holds a deck and a PDF of its own.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
from typing import Any
import uuid

from botocore.exceptions import ClientError
import httpx
import litellm
from PIL import Image
import pptx
import pytest
import pytest_asyncio
import sqlalchemy as sa

from agentflow_core import file_views
from agentflow_core.agents.hydration_retention import (
    EVICTION_SIZE_THRESHOLD,
    HYDRATION_TTL_USER_TURNS,
    replay_tool_result_evictions,
)
from agentflow_core.attachments.ingestion import ingest_file
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.budget.funder_runtime import close_funder_runtime, start_funder_runtime
from agentflow_core.bundled.tools.attachments.view_file import view_file
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.citations.citation_locator import build_kb_document_locator
from agentflow_core.config import settings as config
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.document_parsing import slide_archive
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.knowledge import kb_registry
from agentflow_core.knowledge.sources import slide_deck
from agentflow_core.model_requests.message_seq import SEQ_KEY
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection
from agentflow_core.tools.result_serialization import tool_result_to_json_string
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.pdf_documents import Page, Text, build_pdf
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.fixtures.seeded_tenants import seeded_template, seeded_tenant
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

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio(loop_scope="function"),
]

_REDIS_URL = os.getenv("REDIS_URL")
_U1 = canonical_test_user_id("view-file-u1")
_U2 = canonical_test_user_id("view-file-u2")
_VISION_MODEL = "openai/gpt-5.4"


class _SlideCacheS3(InMemoryS3):
    """Answer a missing object as S3 does, so a cold slide-asset cache read is a miss rather than a test failure."""

    def __call__(self, model: Any, params: dict[str, Any], **kwargs: Any) -> Any:
        if model.name in {"GetObject", "HeadObject"} and not self.failing and params["url_path"] not in self.objects:
            self.operations[model.name] += 1
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "missing"}}, model.name)
        return super().__call__(model, params, **kwargs)


class _Provider:
    """OpenAI-compatible transport: embeddings are deterministic; chat completions (image captioning) are canned."""

    def __init__(self) -> None:
        self.embeddings = DeterministicEmbeddingProvider()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/embeddings"):
            return await self.embeddings.handle(request)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-view-file",
                "object": "chat.completion",
                "created": 0,
                "model": "gpt-5.4",
                "choices": [
                    {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "A chart."}}
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )


@dataclass(frozen=True)
class World:
    tenant: str
    s3: InMemoryS3
    conversation: str
    agent_x: str
    pdf_id: str
    image_id: str
    note_id: str
    deck_id: str
    kb_id: str
    kb_deck: str
    kb_pdf: str
    capture_id: str


def _deck(*titles: str) -> bytes:
    presentation = pptx.Presentation()
    for title in titles:
        presentation.slides.add_slide(presentation.slide_layouts[1]).shapes.title.text = title
    buffer = io.BytesIO()
    presentation.save(buffer)
    return buffer.getvalue()


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (120, 80), (200, 30, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


_FILES = {
    "quarterly.pdf": build_pdf([Page([Text((72, 72), "Revenue page one")]), Page([Text((72, 72), "Margin page two")])]),
    "chart.png": _png(),
    "notes.txt": b"plain notes\n",
    "review.pptx": _deck("Kickoff slide", "Roadmap slide"),
}


async def _upload(directory: Path, *, tenant: str, name: str, conversation_id: str, source: str | None = None) -> str:
    path = directory / name
    path.write_bytes(_FILES[name])
    result = await ingest_file(
        file_path=str(path),
        original_filename=name,
        agent_id="universal",
        conversation_id=conversation_id,
        tenant=tenant,
        uploaded_by_user_id=_U1,
        source=source,
    )
    return result["file_id"]


async def _kb_sources(tenant: str, directory: Path, agent_id: str) -> tuple[str, str, str]:
    kb_dir = directory / "kb"
    kb_dir.mkdir()
    (kb_dir / "kb_deck.pptx").write_bytes(_deck("KB intro slide", "KB timeline slide", "KB closing slide"))
    (kb_dir / "kb_report.pdf").write_bytes(build_pdf([Page([Text((72, 72), "KB report page")])]))
    kb = make_knowledge_base(
        name="View File Sources",
        description="deck and report",
        source_paths=[str(kb_dir / "kb_deck.pptx"), str(kb_dir / "kb_report.pdf")],
        tenant=tenant,
        created_by_user_id=_U1,
    )
    await kb.save_to_database()
    await kb.initialize()
    await kb.build_or_load()
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = await session.execute(
            sa.text("SELECT DISTINCT document_id, source_file FROM kb_documents WHERE kb_id = :kb_id"),
            {"kb_id": kb.id},
        )
        documents = {Path(row.source_file).name: row.document_id for row in rows}
    kb_registry.clear(global_clear=True)
    assert await AgentCatalogStore(db).assign_knowledge_base(agent_id, kb.id)
    return (
        kb.id,
        build_kb_document_locator(kb.id, documents["kb_deck.pptx"]),
        build_kb_document_locator(kb.id, documents["kb_report.pdf"]),
    )


_OFFICE = "/test/soffice"


@pytest.fixture
def office_processes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace only the LibreOffice and Tesseract processes, as the slide preparation tests do.

    The converter writes one PDF page per slide of the deck it is given, titled like the slide; OCR returns a fixed
    line. Deck reading, PDFium rendering, the asset archive, storage and every later read stay real.
    """
    run_process = subprocess.run
    native_parser = slide_deck.run_native_parser
    native_binary_job = slide_deck.run_native_binary_job
    monkeypatch.setattr(slide_deck.shutil, "which", lambda _name: _OFFICE)

    async def converter(reader, file_path, **options):
        if reader != "office_convert":
            return await native_parser(reader, file_path, **options)
        arguments = options["arguments"]
        source = Path(file_path)
        titles = [slide.shapes.title.text for slide in pptx.Presentation(str(source)).slides]
        output = Path(arguments[arguments.index("--outdir") + 1]) / (source.stem + ".pdf")
        output.write_bytes(build_pdf([Page([Text((30, 50), title)], (640, 360)) for title in titles]))

    async def render_archive(reader, *args, **options):
        if reader == "slide_archive":
            return await asyncio.to_thread(slide_archive._render_archive, Path(args[0]), *args[1:], **options)
        return await native_binary_job(reader, *args, **options)

    def tesseract(arguments: list[str], **kwargs: Any) -> Any:
        if arguments[0] != _OFFICE:
            return run_process(arguments, **kwargs)
        return SimpleNamespace(stdout=b"slide OCR\n")

    monkeypatch.setattr(slide_deck, "run_native_parser", converter)
    monkeypatch.setattr(slide_deck, "run_native_binary_job", render_archive)
    monkeypatch.setattr(slide_archive.subprocess, "run", tesseract)


@dataclass(frozen=True)
class _Seed:
    """The module's uploads and KB sources: their stored objects and the ids that name them."""

    s3_objects: dict[str, bytes]
    conversation: str
    agent_x: str
    ids: dict[str, str]
    capture_id: str
    kb_id: str
    kb_deck: str
    kb_pdf: str


async def _seed_world(tenant: str, directory: Path) -> _Seed:
    """Bootstrap the catalog, upload every file and build the KB through the production ingestion paths."""
    await bootstrap_tenant(await get_database())
    with in_memory_s3(tenant, _SlideCacheS3()) as s3:
        await publish_user_budget_projection(tenant)
        set_full_context_fixture(bearer_token=None, tenant_id=tenant, user_id=_U1)
        conversation = (await ConversationService.create_conversation(owner_user_id=_U1, title="Quarterly review")).id
        ids = {
            name: await _upload(directory, tenant=tenant, name=name, conversation_id=conversation) for name in _FILES
        }
        capture_id = await _upload(
            directory, tenant=tenant, name="chart.png", conversation_id=conversation, source="artifact_image"
        )
        agent_x = await create_agent("view-file-x")
        kb_id, kb_deck, kb_pdf = await _kb_sources(tenant, directory, agent_x)
        clear_context()
    return _Seed(
        s3_objects=dict(s3.objects),
        conversation=conversation,
        agent_x=agent_x,
        ids=ids,
        capture_id=capture_id,
        kb_id=kb_id,
        kb_deck=kb_deck,
        kb_pdf=kb_pdf,
    )


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def view_file_template(tmp_path_factory: pytest.TempPathFactory):
    """The files every test views, ingested once per module and worker inside the first test's environment."""

    async def seed(tenant: str) -> _Seed:
        return await _seed_world(tenant, tmp_path_factory.mktemp("view-file"))

    async with seeded_template(seed) as template:
        yield template


@pytest_asyncio.fixture(scope="function", loop_scope="function")
async def view_file_world(
    view_file_template, monkeypatch: pytest.MonkeyPatch, office_processes: None
) -> AsyncIterator[World]:
    """The module's files in this test's own tenant database and object store, both discarded afterwards."""
    if not _REDIS_URL:
        pytest.fail("view_file integration tests require REDIS_URL for KB admission")
    monkeypatch.setattr(config.settings, "REDIS_URL", _REDIS_URL)
    previous_session = litellm.aclient_session
    client = httpx.AsyncClient(transport=httpx.MockTransport(_Provider().handle))
    from agentflow_core.llm import http_client as provider_http

    monkeypatch.setattr(provider_http, "get_shared_http_client", lambda: client)
    litellm.aclient_session = client
    litellm.in_memory_llm_clients_cache.flush_cache()
    await start_funder_runtime()
    tenant = f"processing-test-view-file-{uuid.uuid4().hex[:12]}"
    try:
        async with seeded_tenant(view_file_template, tenant) as seed:
            try:
                with in_memory_s3(tenant, _SlideCacheS3()) as s3:
                    s3.objects.update(seed.s3_objects)
                    await publish_user_budget_projection(tenant)
                    yield World(
                        tenant=tenant,
                        s3=s3,
                        conversation=seed.conversation,
                        agent_x=seed.agent_x,
                        pdf_id=seed.ids["quarterly.pdf"],
                        image_id=seed.ids["chart.png"],
                        note_id=seed.ids["notes.txt"],
                        deck_id=seed.ids["review.pptx"],
                        kb_id=seed.kb_id,
                        kb_deck=seed.kb_deck,
                        kb_pdf=seed.kb_pdf,
                        capture_id=seed.capture_id,
                    )
            finally:
                clear_context()
                kb_registry.clear(global_clear=True)
    finally:
        await close_funder_runtime()
        litellm.aclient_session = previous_session
        litellm.in_memory_llm_clients_cache.flush_cache()
        await client.aclose()


async def _view(
    view_file_world: World, *, user_id: str = _U1, request_context: RuntimeContext | None = None, **arguments: Any
) -> list:
    return await run_tool(
        view_file,
        {"previous_observations": "", **arguments},
        tenant=view_file_world.tenant,
        user_id=user_id,
        agent_id=view_file_world.agent_x,
        conversation_id=view_file_world.conversation,
        request_context=request_context,
    )


def _history(earlier_turns: list[dict[str, Any]], arguments: dict[str, Any], result: dict[str, Any]) -> list:
    return [
        *earlier_turns,
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "view",
                    "type": "function",
                    "function": {"name": "view_file", "arguments": json.dumps(arguments)},
                }
            ],
        },
        {"role": "tool", "name": "view_file", "tool_call_id": "view", "content": json.dumps(result)},
    ]


async def _dispatch(
    view_file_world: World,
    history: list[dict[str, Any]],
    *,
    model: str = _VISION_MODEL,
    conversation_id: str | None = None,
) -> list:
    async with tenant_context(view_file_world.tenant):
        set_full_context_fixture(
            bearer_token=None, tenant_id=view_file_world.tenant, user_id=_U1, agent_id=view_file_world.agent_x
        )
        try:
            return await file_views.append_view_images(
                history, model=model, conversation_id=conversation_id or view_file_world.conversation
            )
        finally:
            clear_context()


def _images(request: list[dict[str, Any]]) -> list[Image.Image]:
    parts = request[-1]["content"]
    return [
        Image.open(io.BytesIO(base64.b64decode(part["image_url"]["url"].split(",", 1)[1])))
        for part in parts
        if part["type"] == "image_url"
    ]


def _labels(request: list[dict[str, Any]]) -> list[str]:
    return [part["text"] for part in request[-1]["content"] if part["type"] == "text"]


async def test_a_pdf_page_reaches_the_model_as_pixels_and_history_keeps_only_its_reference(
    view_file_world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core visual evidence works without an unrelated integration token and retains reference-only history."""
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    arguments = {"source": view_file_world.pdf_id, "pages": [2]}
    result = tool_result(await _view(view_file_world, **arguments))
    assert result["kind"] == "pdf" and result["page_count"] == 2
    assert "Margin page two" in result["evidence"][0]

    history = _history([{"role": "user", "content": "What does page 2 show?"}], arguments, result)
    durable = json.dumps(history)
    request = await _dispatch(view_file_world, history)

    [image] = _images(request)
    assert max(image.size) == 1600
    assert any(f"Source: {view_file_world.pdf_id}; page 2; full page" == label for label in _labels(request))
    assert json.dumps(history) == durable and "data:image" not in durable


async def test_an_image_from_an_earlier_turn_is_shown_again_without_pages(view_file_world: World) -> None:
    """Fails when an image attached in an earlier turn cannot be shown later, or when pages are accepted for it."""
    rejected = tool_error(await _view(view_file_world, source=view_file_world.image_id, pages=[1]))
    assert "omit them for an image" in rejected["error_message"]

    arguments = {"source": view_file_world.image_id}
    result = tool_result(await _view(view_file_world, **arguments))
    assert result["kind"] == "image" and "evidence" not in result
    earlier_turns = [
        {"role": "user", "content": f"Here is the chart (file_id={view_file_world.image_id})."},
        {"role": "assistant", "content": "Noted."},
        {"role": "user", "content": "What color were the bars in the chart I sent earlier?"},
    ]
    request = await _dispatch(view_file_world, _history(earlier_turns, arguments, result))

    [image] = _images(request)
    assert image.size == (120, 80) and image.convert("RGB").getpixel((5, 5)) == (200, 30, 30)
    assert f"Source: {view_file_world.image_id}; image" in _labels(request)


async def test_attachment_slides_render_from_the_prepared_deck(view_file_world: World) -> None:
    """Fails when an uploaded deck's slides are not prepared, evidenced and rendered as physical slides."""
    arguments = {"source": view_file_world.deck_id, "pages": [1, 2]}
    result = tool_result(await _view(view_file_world, **arguments))
    assert result["kind"] == "slides" and result["page_count"] == 2
    assert "Roadmap slide" in result["evidence"][1]

    request = await _dispatch(view_file_world, _history([{"role": "user", "content": "Review"}], arguments, result))
    assert len(_images(request)) == 2
    assert f"Source: {view_file_world.deck_id}; physical slide 2; full slide" in _labels(request)


async def test_knowledge_base_decks_and_pdfs_are_viewed_by_kb_source(view_file_world: World) -> None:
    """Fails when a kb:// deck or PDF cannot be viewed through the same tool and dispatch path."""
    deck_arguments = {"source": view_file_world.kb_deck, "pages": [3]}
    deck = tool_result(await _view(view_file_world, **deck_arguments))
    assert deck["kind"] == "slides" and deck["page_count"] == 3
    assert "KB closing slide" in deck["evidence"][0]
    request = await _dispatch(
        view_file_world, _history([{"role": "user", "content": "Last slide?"}], deck_arguments, deck)
    )
    assert len(_images(request)) == 1

    pdf_arguments = {"source": view_file_world.kb_pdf, "pages": [1]}
    pdf = tool_result(await _view(view_file_world, **pdf_arguments))
    assert pdf["kind"] == "pdf" and "KB report page" in pdf["evidence"][0]
    request = await _dispatch(view_file_world, _history([{"role": "user", "content": "Report?"}], pdf_arguments, pdf))
    assert len(_images(request)) == 1


async def test_a_kb_the_selected_scope_does_not_bind_is_not_viewable(view_file_world: World) -> None:
    """Fails when view_file shows a document from a KB that is assigned to the agent and owned by the selected scope
    but left out of that scope's KB bindings, which retrieval and read_kb_document refuse."""
    account = ScopeRef(provider="fake", scope_type="account", scope_id="athens")
    async with tenant_context(view_file_world.tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    "UPDATE knowledge_bases SET owner_provider = :provider, owner_scope_type = :scope_type, "
                    "owner_scope_id = :scope_id WHERE id = :kb_id"
                ),
                {**account.model_dump(), "kb_id": view_file_world.kb_id},
            )
            await session.commit()
    kb_registry.clear(global_clear=True)

    def scope(bound_kb_ids: frozenset[str]) -> RuntimeContext:
        return RuntimeContext(
            memory_enabled=True,
            knowledge_base_scope=KnowledgeBaseScopeProjection(
                authority=KnowledgeBaseScopeAuthority(selected_path=(account,)),
                effective_kb_ids=bound_kb_ids,
                exact_projection=True,
            ),
        )

    arguments = {"source": view_file_world.kb_pdf, "pages": [1]}
    bound = tool_result(
        await _view(view_file_world, request_context=scope(frozenset({view_file_world.kb_id})), **arguments)
    )
    assert "KB report page" in bound["evidence"][0]

    error = tool_error(await _view(view_file_world, request_context=scope(frozenset()), **arguments))
    assert error["error_type"] == "NOT_FOUND"


async def test_a_page_beyond_the_file_states_the_page_count(view_file_world: World) -> None:
    """Fails when an out-of-range page is not rejected with the file's page count."""
    error = tool_error(await _view(view_file_world, source=view_file_world.pdf_id, pages=[3]))
    assert "This file has 2 pages" in error["error_message"]


async def test_an_unsupported_type_names_the_supported_ones_and_points_to_read_attachment(
    view_file_world: World,
) -> None:
    """Fails when a text file is accepted, or the error does not name supported types and the text reader."""
    error = tool_error(await _view(view_file_world, source=view_file_world.note_id, pages=[1]))
    assert error["error_type"] == "UNSUPPORTED_FILE_TYPE"
    assert ".pptx" in error["error_message"] and ".png" in error["error_message"]
    assert "read_attachment" in error["error_message"]


async def test_another_users_attachment_is_not_viewable(view_file_world: World) -> None:
    """Fails when a user without access to the conversation can view its attachment."""
    error = tool_error(await _view(view_file_world, user_id=_U2, source=view_file_world.image_id))
    assert error["error_type"] == "ACCESS_DENIED"


async def test_a_model_without_vision_is_told_it_has_not_seen_the_file(view_file_world: World) -> None:
    """Fails when a text-only model receives pixels or is not told that no image was supplied."""
    arguments = {"source": view_file_world.image_id}
    result = tool_result(await _view(view_file_world, **arguments))
    request = await _dispatch(
        view_file_world,
        _history([{"role": "user", "content": "Describe it"}], arguments, result),
        model="text-only-test",
    )
    notice = request[-1]["content"]
    assert isinstance(notice, str)
    assert "does not support vision" in notice and "do not claim to have viewed" in notice


def _inspection(file_id: str) -> list[dict[str, Any]]:
    return [
        {"role": "user", "content": "Inspect the map"},
        {
            "role": "assistant",
            "tool_calls": [
                {"id": "capture", "type": "function", "function": {"name": "interact_artifact", "arguments": "{}"}}
            ],
        },
        {
            "role": "tool",
            "name": "interact_artifact",
            "tool_call_id": "capture",
            "content": json.dumps({"type": "tool_images", "images": [{"file_id": file_id, "caption": "Office map"}]}),
        },
    ]


async def test_an_artifact_inspection_capture_reaches_the_model_through_the_same_projection(
    view_file_world: World,
) -> None:
    """Fails when an artifact inspection capture is not loaded at dispatch, or its reference is replaced by pixels
    in history."""
    history = _inspection(view_file_world.capture_id)
    durable = json.dumps(history)
    request = await _dispatch(view_file_world, history)

    [image] = _images(request)
    assert image.size == (120, 80)
    assert 'Artifact inspection image: "Office map"' in _labels(request)
    assert json.dumps(history) == durable


async def test_an_artifact_inspection_from_another_conversation_or_an_upload_is_not_shown(
    view_file_world: World,
) -> None:
    """Fails when an inspection reference shows a capture outside this conversation or a non-capture upload."""
    for file_id, conversation_id in ((view_file_world.capture_id, "conv_other"), (view_file_world.image_id, None)):
        request = await _dispatch(view_file_world, _inspection(file_id), conversation_id=conversation_id)
        assert _images(request) == []
        assert any("missing or inaccessible" in label for label in _labels(request))


async def test_a_view_evicted_in_an_earlier_turn_leaves_the_current_view_on_dispatch(
    view_file_world: World, tmp_path: Path
) -> None:
    """Fails when hydration eviction places its plain-text stub inside the turn whose view_file results dispatch
    parses as JSON, or when an evicted earlier view displaces the current turn's view."""
    ledger = tmp_path / "ledger.pdf"
    ledger.write_bytes(
        build_pdf(
            [
                Page(
                    [
                        Text((36, 40 + 11 * line), f"Ledger line {line:02d} " + "audited balance " * 6)
                        for line in range(64)
                    ]
                )
            ]
        )
    )
    async with tenant_context(view_file_world.tenant):
        set_full_context_fixture(bearer_token=None, tenant_id=view_file_world.tenant, user_id=_U1)
        try:
            ledger_id = (
                await ingest_file(
                    file_path=str(ledger),
                    original_filename="ledger.pdf",
                    agent_id="universal",
                    conversation_id=view_file_world.conversation,
                    tenant=view_file_world.tenant,
                    uploaded_by_user_id=_U1,
                )
            )["file_id"]
        finally:
            clear_context()
    earlier_arguments = {"source": ledger_id, "pages": [1]}
    earlier_content = tool_result_to_json_string(
        tool_result(await _view(view_file_world, **earlier_arguments)),
        tool_name="view_file",
        tool_call_id="earlier_view",
    )
    assert len(earlier_content) >= EVICTION_SIZE_THRESHOLD
    current_arguments = {"source": view_file_world.image_id}
    current_result = tool_result(await _view(view_file_world, **current_arguments))

    history: list[dict[str, Any]] = [
        {"role": "user", "content": "Read the ledger page."},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "earlier_view",
                    "type": "function",
                    "function": {"name": "view_file", "arguments": json.dumps(earlier_arguments)},
                }
            ],
        },
        {"role": "tool", "name": "view_file", "tool_call_id": "earlier_view", "content": earlier_content, SEQ_KEY: 3},
        {"role": "assistant", "content": "Every ledger line is audited."},
    ]
    for turn in range(HYDRATION_TTL_USER_TURNS - 1):
        history += [{"role": "user", "content": f"Follow-up {turn}"}, {"role": "assistant", "content": "Noted."}]
    history = _history(
        history + [{"role": "user", "content": "What color are the chart bars?"}], current_arguments, current_result
    )

    async with tenant_context(view_file_world.tenant):
        replay_tool_result_evictions(history, evicted_through_seq=3)
    assert history[2]["content"].startswith("[Evicted view_file result.")

    request = await _dispatch(view_file_world, history)

    [image] = _images(request)
    assert image.convert("RGB").getpixel((5, 5)) == (200, 30, 30)
    assert f"Source: {view_file_world.image_id}; image" in _labels(request)
