"""An attachment's text is extracted once and every read returns the stored extraction.

Uploads go through the real attachments route or ``ingest_file`` against the session tenant database. Reads go through
the production entry points: the chat-turn fetch (``gather_attachment_contents``), the viewer route and
``read_attachment`` pages. S3 is served in memory at the botocore boundary and the vision description is stubbed at the
analyzer's provider call; everything between runs as in production.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
import hashlib
import io
import os
from pathlib import Path
import threading
from typing import Any
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from PIL import Image
import pytest
from reportlab.pdfgen import canvas
from sqlalchemy import text

from agentflow_core.app.asgi import app
from agentflow_core.app.endpoints import shared as shared_endpoint
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.attachments import (
    get_attachment_metadata,
    parsers as attachment_parsers,
    reader as attachment_reader,
)
from agentflow_core.attachments.extracted_text import extracted_text_key
from agentflow_core.attachments.ingestion import ingest_file
from agentflow_core.attachments.reader import ATTACHMENT_READER_TOOL_NAME, read_attachment_page
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import close_database, get_database, set_current_tenant
from agentflow_core.exceptions import ToolError
from agentflow_core.file_inputs.user_content import gather_attachment_contents
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.storage.s3_service import get_s3_service
from agentflow_core.vision.analyzer import VisionAnalyzer
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture
from tests.integration.tools.kb_files_world import InMemoryS3, in_memory_s3, isolated_provider_environment

pytestmark = [pytest.mark.integration, pytest.mark.database]

_ADMIN_SUBJECT = "auth0|tenant-admin"
# Contains "unavailable": a real description is stored whatever words it uses.
_DESCRIPTION = "A red rectangle above a banner reading 'Service unavailable'."


@dataclass
class Vision:
    """The vision provider boundary: counts calls and answers with a numbered description."""

    calls: int = 0

    def description(self, call: int) -> str:
        return _DESCRIPTION if call == 1 else f"{_DESCRIPTION} (call {call})"


@dataclass(frozen=True)
class World:
    client: AsyncClient
    vision: Vision
    s3: InMemoryS3
    tenant: str
    agent_id: str
    conversation_id: str
    user_id: str


def _png(color: tuple[int, int, int] = (200, 30, 30)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _pdf(path: Path, pages: int) -> None:
    document = canvas.Canvas(str(path))
    for page in range(1, pages + 1):
        for line in range(40):
            document.drawString(40, 780 - line * 18, f"page {page} line {line} gauge reading {page * 100 + line}")
        document.showPage()
    document.save()


@pytest.fixture
def vision(monkeypatch: pytest.MonkeyPatch) -> Iterator[Vision]:
    boundary = Vision()

    async def _describe(self, image_bytes: bytes, prompt: str, mime_type: str = "image/png", **_kwargs) -> str:
        boundary.calls += 1
        call = boundary.calls
        # Yield so concurrent first reads overlap inside the provider call.
        await asyncio.sleep(0.05)
        return boundary.description(call)

    monkeypatch.setattr(VisionAnalyzer, "analyze_image_from_bytes", _describe)
    environment = isolated_provider_environment()
    next(environment)
    yield boundary
    next(environment, None)


@pytest.fixture
async def extracted_text_world(app_dependency_overrides, vision: Vision) -> AsyncIterator[World]:
    tenant = os.environ["TENANT"]
    with in_memory_s3(tenant) as s3:
        set_current_tenant(tenant)
        await close_database()
        user_id = canonical_test_user_id(_ADMIN_SUBJECT)
        principal = authenticated_principal_fixture(
            user_id=user_id,
            email="tenant-admin@example.com",
            tenant_name=tenant,
            principal_type="user",
            token_scopes=["agentflow:admin"],
        )
        app_dependency_overrides[get_current_user] = lambda: principal
        set_full_context_fixture(None, tenant, user_id, auth_principal=principal, is_tenant_admin=True)
        try:
            previous_registry = shared_endpoint.get_agent_registry()
        except RuntimeError:
            previous_registry = None
        shared_endpoint.set_agent_registry(DatabaseBackedRegistry())
        agent_id = str(uuid4())
        await AgentCatalogStore(await get_database()).create_agent(
            AgentConfig(
                id=agent_id, name=f"ExtractOnce{uuid4().hex}", description="Extract once", is_system_agent=False
            )
        )
        conversation = await ConversationService.create_conversation(
            owner_user_id=user_id, title="Extract once", agent_id=agent_id
        )
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                yield World(client, vision, s3, tenant, agent_id, conversation.id, user_id)
        finally:
            async with (await get_database()).async_session_factory() as session:
                await session.execute(
                    text("DELETE FROM attachments WHERE conversation_id = :id"), {"id": conversation.id}
                )
                await session.commit()
            await ConversationService.delete_conversation(conversation.id)
            async with (await get_database()).async_session_factory() as session:
                await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
                await session.commit()
            shared_endpoint.set_agent_registry(previous_registry)
            clear_context()
            await close_database()
            set_current_tenant(None)


async def _ingest(extracted_text_world: World, path: Path, *, source: str | None = None) -> str:
    result = await ingest_file(
        file_path=str(path),
        original_filename=path.name,
        agent_id=extracted_text_world.agent_id,
        conversation_id=extracted_text_world.conversation_id,
        tenant=extracted_text_world.tenant,
        uploaded_by_user_id=extracted_text_world.user_id,
        source=source,
    )
    return result["file_id"]


async def _chat_turn_text(file_id: str) -> str:
    [payload] = await gather_attachment_contents([file_id])
    return payload["content"]["text"]


async def _viewer_text(extracted_text_world: World, file_id: str) -> str:
    response = await extracted_text_world.client.get(
        f"/api/v1/agents/{extracted_text_world.agent_id}/attachments/{file_id}/content"
    )
    assert response.status_code == 200, response.text
    return response.json()["content"]


async def _read_page(extracted_text_world: World, file_id: str, *, start_line: int = 1, max_lines: int = 20) -> str:
    metadata = await get_attachment_metadata(file_id, tenant=extracted_text_world.tenant)
    assert metadata is not None
    return await read_attachment_page(
        metadata,
        start_line=start_line,
        max_lines=max_lines,
        tenant_id=extracted_text_world.tenant,
        tool_name=ATTACHMENT_READER_TOOL_NAME,
    )


async def _make_pre_extraction_row(extracted_text_world: World, file_id: str) -> str:
    """Return the row to its state before stored text: no extraction object and no recorded checksum."""
    metadata = await get_attachment_metadata(file_id, tenant=extracted_text_world.tenant)
    assert metadata is not None
    stored_key = extracted_text_key(metadata["s3_key"], metadata["content_hash"])
    await get_s3_service(extracted_text_world.tenant).delete_file(stored_key)
    async with (await get_database()).async_session_factory() as session:
        await session.execute(
            text(
                "UPDATE attachments SET extra_metadata = (extra_metadata::jsonb - 'content_hash')::json WHERE id = :id"
            ),
            {"id": file_id},
        )
        await session.commit()
    return stored_key


def _stored_object_paths(s3: InMemoryS3) -> list[str]:
    return [key for key in s3.objects if key.endswith(".text-v1.json")]


async def test_image_is_described_once_at_upload_and_every_read_returns_that_description(
    extracted_text_world: World,
) -> None:
    upload = await extracted_text_world.client.post(
        f"/api/v1/agents/{extracted_text_world.agent_id}/attachments",
        data={"conversation_id": extracted_text_world.conversation_id},
        files={"file": ("photo.png", _png(), "image/png")},
    )
    assert upload.status_code == 200, upload.text
    file_id = upload.json()["file_id"]
    assert extracted_text_world.vision.calls == 1

    chat_text = await _chat_turn_text(file_id)
    viewer_text = await _viewer_text(extracted_text_world, file_id)
    page = await _read_page(extracted_text_world, file_id)

    assert extracted_text_world.vision.calls == 1
    assert chat_text == _DESCRIPTION
    assert viewer_text == _DESCRIPTION
    assert _DESCRIPTION in page


async def test_chart_png_upload_and_reads_make_no_vision_call(extracted_text_world: World, tmp_path: Path) -> None:
    chart = tmp_path / "chart.png"
    chart.write_bytes(_png((10, 120, 200)))
    file_id = await _ingest(extracted_text_world, chart, source="chart_png")

    chat_text = await _chat_turn_text(file_id)
    viewer_text = await _viewer_text(extracted_text_world, file_id)

    assert extracted_text_world.vision.calls == 0
    assert chat_text == viewer_text == "Image: chart.png (64x48, PNG)"


async def test_row_without_stored_text_is_extracted_on_first_read_only(
    extracted_text_world: World, tmp_path: Path
) -> None:
    image = tmp_path / "legacy.png"
    image.write_bytes(_png((0, 160, 60)))
    file_id = await _ingest(extracted_text_world, image)
    stored_key = await _make_pre_extraction_row(extracted_text_world, file_id)
    assert extracted_text_world.vision.calls == 1
    assert _stored_object_paths(extracted_text_world.s3) == []

    first = await _chat_turn_text(file_id)
    assert extracted_text_world.vision.calls == 2
    metadata = await get_attachment_metadata(file_id, tenant=extracted_text_world.tenant)
    assert metadata is not None
    assert extracted_text_key(metadata["s3_key"], metadata["content_hash"]) == stored_key
    assert len(_stored_object_paths(extracted_text_world.s3)) == 1

    second = await _chat_turn_text(file_id)
    viewer_text = await _viewer_text(extracted_text_world, file_id)
    assert extracted_text_world.vision.calls == 2
    assert first == second == viewer_text == extracted_text_world.vision.description(2)


async def test_concurrent_first_reads_of_a_row_without_stored_text_return_one_stored_text(
    extracted_text_world: World, tmp_path: Path
) -> None:
    image = tmp_path / "legacy-concurrent.png"
    image.write_bytes(_png((90, 90, 0)))
    file_id = await _ingest(extracted_text_world, image)
    await _make_pre_extraction_row(extracted_text_world, file_id)

    texts = await asyncio.gather(_chat_turn_text(file_id), _chat_turn_text(file_id))
    calls_after_first_reads = extracted_text_world.vision.calls

    assert texts[0] == texts[1]
    assert len(_stored_object_paths(extracted_text_world.s3)) == 1
    assert await _chat_turn_text(file_id) == texts[0]
    assert extracted_text_world.vision.calls == calls_after_first_reads


async def test_pdf_pages_are_read_from_the_stored_text_without_reparsing(
    extracted_text_world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf = tmp_path / "gauges.pdf"
    _pdf(pdf, pages=80)
    file_id = await _ingest(extracted_text_world, pdf)
    metadata = await get_attachment_metadata(file_id, tenant=extracted_text_world.tenant)
    assert metadata is not None

    parses: list[str] = []
    real_parser = attachment_parsers.run_native_parser

    async def _counting_parser(kind: str, file_path: str, **options: Any) -> dict[str, Any]:
        parses.append(kind)
        return await real_parser(kind, file_path, **options)

    monkeypatch.setattr(attachment_parsers, "run_native_parser", _counting_parser)
    original_reads = extracted_text_world.s3.operations["GetObject"]

    original_bytes = extracted_text_world.s3.downloaded_bytes
    [stored_key] = _stored_object_paths(extracted_text_world.s3)
    expected_bytes = len(extracted_text_world.s3.objects[stored_key])
    first_page = await _read_page(extracted_text_world, file_id, start_line=1, max_lines=20)
    cold_bytes = extracted_text_world.s3.downloaded_bytes - original_bytes
    middle_page = await _read_page(extracted_text_world, file_id, start_line=1601, max_lines=100)
    last_page = await _read_page(extracted_text_world, file_id, start_line=3181, max_lines=200)

    assert parses == []
    assert extracted_text_world.s3.operations["GetObject"] - original_reads == 1
    assert cold_bytes == expected_bytes
    assert extracted_text_world.s3.downloaded_bytes - original_bytes == cold_bytes
    assert "page 1 line 0 gauge reading 100" in first_page
    assert "page 41 line 0 gauge reading 4100" in middle_page
    assert "page 80 line 39 gauge reading 8039" in last_page


async def test_unreadable_row_without_stored_text_is_recorded_unavailable_without_error_text(
    extracted_text_world: World, tmp_path: Path
) -> None:
    sheet = tmp_path / "scenarios.csv"
    sheet.write_text("case,value\nbase,10\n", encoding="utf-8")
    file_id = await _ingest(extracted_text_world, sheet)
    await _make_pre_extraction_row(extracted_text_world, file_id)
    metadata = await get_attachment_metadata(file_id, tenant=extracted_text_world.tenant)
    assert metadata is not None
    original_path = next(path for path in extracted_text_world.s3.objects if path.endswith(metadata["s3_key"]))
    extracted_text_world.s3.objects[original_path] = b"case,value\nbase,10\nnotes,with,extra,commas\n"

    viewer = await extracted_text_world.client.get(
        f"/api/v1/agents/{extracted_text_world.agent_id}/attachments/{file_id}/content"
    )
    [chat_payload] = await gather_attachment_contents([file_id])

    assert viewer.status_code == 200, viewer.text
    assert chat_payload["content"]["text"] == ""
    assert "Could not read" not in chat_payload["content"]["summary"]
    assert chat_payload["metadata"]["processing_status"] == "unavailable"
    assert chat_payload["metadata"]["processing_error_code"] == "parse_failed"
    stored = await get_attachment_metadata(file_id, tenant=extracted_text_world.tenant)
    assert stored is not None
    assert stored["processing_status"] == "unavailable"
    assert stored["processing_error_code"] == "parse_failed"
    assert _stored_object_paths(extracted_text_world.s3) == []


async def test_first_failed_extraction_is_unavailable_instead_of_an_empty_reader_page(
    extracted_text_world: World, tmp_path: Path
) -> None:
    """A legacy ready row whose extraction fails must never become evidence that the document is empty."""
    pdf = tmp_path / "damaged.pdf"
    _pdf(pdf, pages=1)
    file_id = await _ingest(extracted_text_world, pdf)
    await _make_pre_extraction_row(extracted_text_world, file_id)
    metadata = await get_attachment_metadata(file_id, tenant=extracted_text_world.tenant)
    assert metadata is not None
    original_path = next(path for path in extracted_text_world.s3.objects if path.endswith(metadata["s3_key"]))
    extracted_text_world.s3.objects[original_path] = b"not a PDF"

    for _ in range(2):
        with pytest.raises(ToolError) as failure:
            await _read_page(extracted_text_world, file_id)
        assert failure.value.error_type == "ATTACHMENT_UNAVAILABLE"
        assert failure.value.is_retryable is False
    saved = await get_attachment_metadata(file_id, tenant=extracted_text_world.tenant)
    assert saved is not None
    assert saved["processing_status"] == "unavailable"
    assert saved["processing_error_code"] == "parse_failed"


async def test_reader_cache_bounds_retained_text_and_never_crosses_tenant_or_checksum(
    extracted_text_world: World, tmp_path: Path
) -> None:
    """Pages reuse immutable text only within one tenant/version and within the retained byte budget."""
    with attachment_reader.use_text_cache_budget_for_testing(4096):
        files = []
        for name, content in (("first.txt", "A" * 2500), ("second.txt", "B" * 2500), ("oversized.txt", "C" * 5000)):
            path = tmp_path / name
            path.write_text(content)
            files.append((await _ingest(extracted_text_world, path), content))
        first_id, first = files[0]
        second_id, second = files[1]
        large_id, large = files[2]
        before = extracted_text_world.s3.downloaded_bytes
        assert first[:1024] in await _read_page(extracted_text_world, first_id)
        assert second[:1024] in await _read_page(extracted_text_world, second_id)
        assert first[:1024] in await _read_page(extracted_text_world, first_id)
        assert extracted_text_world.s3.downloaded_bytes - before == len(first) * 2 + len(second)
        warm_bytes = extracted_text_world.s3.downloaded_bytes
        assert first[:1024] in await _read_page(extracted_text_world, first_id)
        assert extracted_text_world.s3.downloaded_bytes == warm_bytes
        for _ in range(2):
            assert large[:1024] in await _read_page(extracted_text_world, large_id)
        assert extracted_text_world.s3.downloaded_bytes - warm_bytes == len(large) * 2

        metadata = await get_attachment_metadata(first_id, tenant=extracted_text_world.tenant)
        assert metadata is not None
        # A new checksum must not serve the old snapshot even if the storage path is reused upstream.
        replacement = b"replacement version content"
        original_path = next(key for key in extracted_text_world.s3.objects if key.endswith(metadata["s3_key"]))
        extracted_text_world.s3.objects[original_path] = replacement
        different_version = {**metadata, "content_hash": hashlib.sha256(replacement).hexdigest()}
        version_bytes = extracted_text_world.s3.downloaded_bytes
        assert (
            await attachment_reader.load_attachment_text(
                different_version, tenant_id=extracted_text_world.tenant, tool_name="read_attachment"
            )
            == replacement.decode()
        )
        assert extracted_text_world.s3.downloaded_bytes - version_bytes == len(replacement)
        other_tenant = f"missing-attachment-{uuid4().hex[:12]}"
        with in_memory_s3(other_tenant) as other_bucket:
            with pytest.raises(ToolError) as failure:
                await attachment_reader.load_attachment_text(
                    different_version, tenant_id=other_tenant, tool_name="read_attachment"
                )
            assert failure.value.error_type == "ATTACHMENT_UNAVAILABLE"
            assert other_bucket.downloaded_bytes == 0


async def test_cancelled_text_read_does_not_publish_a_partial_or_failed_cache_entry(
    extracted_text_world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation during storage I/O leaves the next caller responsible for a complete fresh read."""
    path = tmp_path / "cancelled.txt"
    path.write_text("complete original text")
    file_id = await _ingest(extracted_text_world, path)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = InMemoryS3.__call__

    def blocked_get(self, model, params, **kwargs):
        if self is extracted_text_world.s3 and model.name == "GetObject" and not entered.is_set():
            entered.set()
            try:
                if not release.wait(10):
                    raise AssertionError("test did not release the blocked storage read")
                return original(self, model, params, **kwargs)
            finally:
                finished.set()
        return original(self, model, params, **kwargs)

    monkeypatch.setattr(InMemoryS3, "__call__", blocked_get)
    reads = extracted_text_world.s3.operations["GetObject"]
    task = asyncio.create_task(_read_page(extracted_text_world, file_id))
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
        assert await asyncio.to_thread(finished.wait, 10)
    assert "complete original text" in await _read_page(extracted_text_world, file_id)
    assert extracted_text_world.s3.operations["GetObject"] - reads == 2


async def test_html_cache_keeps_extracted_and_authored_source_modes_separate_and_checks_current_status(
    extracted_text_world: World, tmp_path: Path
) -> None:
    """A cached upload extraction is neither authored HTML source nor permission to read unavailable content."""
    html = tmp_path / "webpage.html"
    html.write_text("<html><body><p>Only visible text</p></body></html>")
    file_id = await _ingest(extracted_text_world, html)
    metadata = await get_attachment_metadata(file_id, tenant=extracted_text_world.tenant)
    assert metadata is not None
    assert (
        await attachment_reader.load_attachment_text(
            metadata, tenant_id=extracted_text_world.tenant, tool_name="read_attachment"
        )
        == "Only visible text"
    )
    assert (
        await attachment_reader.load_attachment_text(
            {**metadata, "source": "generated"}, tenant_id=extracted_text_world.tenant, tool_name="read_attachment"
        )
        == html.read_text()
    )
    for status, expected_error in (("unavailable", "ATTACHMENT_UNAVAILABLE"), ("processing", "FILE_PROCESSING")):
        with pytest.raises(ToolError) as failure:
            await attachment_reader.load_attachment_text(
                {**metadata, "processing_status": status},
                tenant_id=extracted_text_world.tenant,
                tool_name="read_attachment",
            )
        assert failure.value.error_type == expected_error
