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
import io
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from PIL import Image
import pytest
from reportlab.pdfgen import canvas
from sqlalchemy import text

from app.asgi import app
from app.endpoints import shared as shared_endpoint
from app.middleware.auth0_middleware import get_current_user
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.attachments import get_attachment_metadata
from framework.attachments.extracted_text import extracted_text_key
from framework.attachments.ingestion import ingest_file
from framework.attachments.parsers import PDFParser
from framework.attachments.reader import ATTACHMENT_READER_TOOL_NAME, read_attachment_page
from framework.context.tool_context import clear_context
from framework.database.connection import close_database, get_database, set_current_tenant
from framework.execution.attachments import gather_attachment_contents
from framework.models.agent_models import AgentConfig
from framework.services.conversation_service import ConversationService
from framework.services.s3_service import get_s3_service
from framework.vision.analyzer import VisionAnalyzer
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture
from tests.integration.tools.kb_files_world import InMemoryS3, in_memory_s3, isolated_provider_environment

pytestmark = [pytest.mark.integration, pytest.mark.database]

_ADMIN_SUBJECT = "dev|local-dev-user"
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
async def world(vision: Vision) -> AsyncIterator[World]:
    tenant = os.environ["TENANT"]
    with in_memory_s3(tenant) as s3:
        set_current_tenant(tenant)
        await close_database()
        user_id = canonical_test_user_id(_ADMIN_SUBJECT)
        principal = authenticated_principal_fixture(
            user_id=user_id,
            email="local-dev-user@example.com",
            tenant_name=tenant,
            principal_type="user",
            token_scopes=[],
        )
        app.dependency_overrides[get_current_user] = lambda: principal
        set_full_context_fixture(None, tenant, user_id, auth_principal=principal, is_tenant_admin=True)
        try:
            previous_registry = shared_endpoint.get_agent_registry()
        except RuntimeError:
            previous_registry = None
        shared_endpoint.set_agent_registry(DatabaseBackedRegistry())
        agent_id = str(uuid4())
        await (await get_database()).create_agent(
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
            app.dependency_overrides.pop(get_current_user, None)
            clear_context()
            await close_database()
            set_current_tenant(None)


async def _ingest(world: World, path: Path, *, source: str | None = None) -> str:
    result = await ingest_file(
        file_path=str(path),
        original_filename=path.name,
        agent_id=world.agent_id,
        conversation_id=world.conversation_id,
        tenant=world.tenant,
        uploaded_by_user_id=world.user_id,
        source=source,
    )
    return result["file_id"]


async def _chat_turn_text(file_id: str) -> str:
    [payload] = await gather_attachment_contents([file_id])
    return payload["content"]["text"]


async def _viewer_text(world: World, file_id: str) -> str:
    response = await world.client.get(f"/api/v1/agents/{world.agent_id}/attachments/{file_id}/content")
    assert response.status_code == 200, response.text
    return response.json()["content"]


async def _read_page(world: World, file_id: str, *, start_line: int = 1, max_lines: int = 20) -> str:
    metadata = await get_attachment_metadata(file_id, tenant=world.tenant)
    assert metadata is not None
    return await read_attachment_page(
        metadata,
        start_line=start_line,
        max_lines=max_lines,
        tenant_id=world.tenant,
        tool_name=ATTACHMENT_READER_TOOL_NAME,
    )


async def _make_pre_extraction_row(world: World, file_id: str) -> str:
    """Return the row to its state before stored text: no extraction object and no recorded checksum."""
    metadata = await get_attachment_metadata(file_id, tenant=world.tenant)
    assert metadata is not None
    stored_key = extracted_text_key(metadata["s3_key"], metadata["content_hash"])
    await get_s3_service(world.tenant).delete_file(stored_key)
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


async def test_image_is_described_once_at_upload_and_every_read_returns_that_description(world: World) -> None:
    upload = await world.client.post(
        f"/api/v1/agents/{world.agent_id}/attachments",
        data={"conversation_id": world.conversation_id},
        files={"file": ("photo.png", _png(), "image/png")},
    )
    assert upload.status_code == 200, upload.text
    file_id = upload.json()["file_id"]
    assert world.vision.calls == 1

    chat_text = await _chat_turn_text(file_id)
    viewer_text = await _viewer_text(world, file_id)
    page = await _read_page(world, file_id)

    assert world.vision.calls == 1
    assert chat_text == _DESCRIPTION
    assert viewer_text == _DESCRIPTION
    assert _DESCRIPTION in page


async def test_chart_png_upload_and_reads_make_no_vision_call(world: World, tmp_path: Path) -> None:
    chart = tmp_path / "chart.png"
    chart.write_bytes(_png((10, 120, 200)))
    file_id = await _ingest(world, chart, source="chart_png")

    chat_text = await _chat_turn_text(file_id)
    viewer_text = await _viewer_text(world, file_id)

    assert world.vision.calls == 0
    assert chat_text == viewer_text == "Image: chart.png (64x48, PNG)"


async def test_row_without_stored_text_is_extracted_on_first_read_only(world: World, tmp_path: Path) -> None:
    image = tmp_path / "legacy.png"
    image.write_bytes(_png((0, 160, 60)))
    file_id = await _ingest(world, image)
    stored_key = await _make_pre_extraction_row(world, file_id)
    assert world.vision.calls == 1
    assert _stored_object_paths(world.s3) == []

    first = await _chat_turn_text(file_id)
    assert world.vision.calls == 2
    metadata = await get_attachment_metadata(file_id, tenant=world.tenant)
    assert metadata is not None
    assert extracted_text_key(metadata["s3_key"], metadata["content_hash"]) == stored_key
    assert len(_stored_object_paths(world.s3)) == 1

    second = await _chat_turn_text(file_id)
    viewer_text = await _viewer_text(world, file_id)
    assert world.vision.calls == 2
    assert first == second == viewer_text == world.vision.description(2)


async def test_concurrent_first_reads_of_a_row_without_stored_text_return_one_stored_text(
    world: World, tmp_path: Path
) -> None:
    image = tmp_path / "legacy-concurrent.png"
    image.write_bytes(_png((90, 90, 0)))
    file_id = await _ingest(world, image)
    await _make_pre_extraction_row(world, file_id)

    texts = await asyncio.gather(_chat_turn_text(file_id), _chat_turn_text(file_id))
    calls_after_first_reads = world.vision.calls

    assert texts[0] == texts[1]
    assert len(_stored_object_paths(world.s3)) == 1
    assert await _chat_turn_text(file_id) == texts[0]
    assert world.vision.calls == calls_after_first_reads


async def test_pdf_pages_are_read_from_the_stored_text_without_reparsing(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf = tmp_path / "gauges.pdf"
    _pdf(pdf, pages=5)
    file_id = await _ingest(world, pdf)
    metadata = await get_attachment_metadata(file_id, tenant=world.tenant)
    assert metadata is not None

    parses: list[Any] = []
    real_parse = PDFParser._parse

    async def _counting_parse(self: PDFParser, file_path: str, max_length: int | None) -> dict[str, Any]:
        parses.append(max_length)
        return await real_parse(self, file_path, max_length)

    monkeypatch.setattr(PDFParser, "_parse", _counting_parse)
    original_reads = world.s3.operations["GetObject"]

    first_page = await _read_page(world, file_id, start_line=1, max_lines=20)
    last_page = await _read_page(world, file_id, start_line=190, max_lines=20)

    assert parses == []
    # One GetObject per page: the stored extraction, never the original.
    assert world.s3.operations["GetObject"] - original_reads == 2
    assert "page 1 line 0 gauge reading 100" in first_page
    assert "page 5 line 39 gauge reading 539" in last_page


async def test_unreadable_row_without_stored_text_is_recorded_unavailable_without_error_text(
    world: World, tmp_path: Path
) -> None:
    sheet = tmp_path / "scenarios.csv"
    sheet.write_text("case,value\nbase,10\n", encoding="utf-8")
    file_id = await _ingest(world, sheet)
    await _make_pre_extraction_row(world, file_id)
    metadata = await get_attachment_metadata(file_id, tenant=world.tenant)
    assert metadata is not None
    original_path = next(path for path in world.s3.objects if path.endswith(metadata["s3_key"]))
    world.s3.objects[original_path] = b"case,value\nbase,10\nnotes,with,extra,commas\n"

    viewer = await world.client.get(f"/api/v1/agents/{world.agent_id}/attachments/{file_id}/content")
    [chat_payload] = await gather_attachment_contents([file_id])

    assert viewer.status_code == 200, viewer.text
    assert chat_payload["content"]["text"] == ""
    assert "Could not read" not in chat_payload["content"]["summary"]
    assert chat_payload["metadata"]["processing_status"] == "unavailable"
    assert chat_payload["metadata"]["processing_error_code"] == "parse_failed"
    stored = await get_attachment_metadata(file_id, tenant=world.tenant)
    assert stored is not None
    assert stored["processing_status"] == "unavailable"
    assert stored["processing_error_code"] == "parse_failed"
    assert _stored_object_paths(world.s3) == []
