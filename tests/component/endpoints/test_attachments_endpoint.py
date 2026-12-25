"""Focused tests for universal attachment upload ownership checks."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
import shutil
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException, UploadFile
import pytest

from agentflow_core.app.endpoints import attachments
from agentflow_core.identity.principal import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory


def _user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|u1"),
        email="u1@example.com",
        tenant_name="tenant-a",
        name="User One",
    )


def _file() -> UploadFile:
    return UploadFile(filename="notes.txt", file=BytesIO(b"hello"), size=5)


def _ingest_result() -> dict:
    return {
        "metadata": {
            "file_id": "file-1",
            "original_name": "notes.txt",
            "file_type": ".txt",
            "file_size": 5,
            "estimated_tokens": 1,
            "summary": "hello",
            "uploaded_at": "2026-04-25T12:00:00Z",
        }
    }


async def test_universal_upload_requires_upload_access_with_current_user_id():
    require_access = AsyncMock(return_value=None)
    ingest_file = AsyncMock(return_value=_ingest_result())

    with (
        patch.object(attachments, "require_attachment_upload_access", new=require_access),
        patch.object(attachments, "ingest_file", new=ingest_file),
    ):
        response = await attachments.upload_universal_attachment(
            current_user=_user(),
            conversation_id="conv-1",
            file=_file(),
        )

    require_access.assert_awaited_once_with("conv-1", canonical_test_user_id("auth0|u1"))
    assert response.file_id == "file-1"


async def test_a_chat_only_member_has_smaller_upload_limits(monkeypatch: pytest.MonkeyPatch):
    """Fails if a chat-only member can upload past the byte or count limit, or if anyone else meets either."""
    stored = AsyncMock(return_value=1)
    monkeypatch.setattr(attachments, "get_database", AsyncMock())
    monkeypatch.setattr(attachments.AttachmentStore, "count_uploaded_by", stored)
    monkeypatch.setattr(attachments, "ingest_file", AsyncMock(return_value=_ingest_result()))
    monkeypatch.setattr(attachments.settings, "AGENTFLOW_CHAT_ONLY_MAX_UPLOAD_BYTES", 4)
    monkeypatch.setattr(attachments.settings, "AGENTFLOW_CHAT_ONLY_MAX_UPLOADS", 1)

    async def upload():
        return await attachments.upload_universal_attachment(
            current_user=_user(), conversation_id=None, source=None, file=_file()
        )

    assert (await upload()).file_id == "file-1"
    stored.assert_not_awaited()

    monkeypatch.setattr(attachments.settings, "AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS", frozenset({"tenant-a"}))
    with pytest.raises(HTTPException) as full:
        await upload()
    assert (full.value.status_code, full.value.code) == (403, "attachment_storage_limit_reached")

    stored.return_value = 0
    with pytest.raises(HTTPException) as too_large:
        await upload()
    assert (too_large.value.status_code, too_large.value.code) == (400, "attachment_too_large")
    assert (await attachments.get_universal_attachment_policy(_user()))["max_file_size_bytes"] == 4


async def test_upload_stream_rejects_oversized_body_without_buffering_the_full_payload():
    class _ChunkedUpload:
        size = None

        def __init__(self):
            self.chunks = [b"1" * (1024 * 1024)] * 100 + [b"2", b"unread"]
            self.read_sizes = []

        async def read(self, size: int):
            self.read_sizes.append(size)
            return self.chunks.pop(0) if self.chunks else b""

    upload = _ChunkedUpload()

    with pytest.raises(HTTPException) as exc_info:
        await attachments._write_upload_to_temp(upload, "large.txt")

    assert exc_info.value.status_code == 400
    assert "max: 100MB" in exc_info.value.detail
    assert upload.read_sizes == [1024 * 1024] * 101
    assert upload.chunks == [b"unread"]


@pytest.mark.parametrize(
    ("filename", "staged_name"),
    [("notes.txt", "notes.txt"), ("../../escape.txt", "escape.txt"), ("/etc/passwd", "passwd")],
)
async def test_upload_stream_stages_the_file_under_its_own_temp_dir(filename, staged_name):
    temp_dir, file_path = await attachments._write_upload_to_temp(_file(), filename)
    try:
        staged = Path(file_path)
        assert staged.parent == Path(temp_dir).resolve()
        assert staged.name == staged_name
        assert staged.read_bytes() == b"hello"
    finally:
        shutil.rmtree(temp_dir)


async def test_universal_upload_rejects_padded_conversation_id_before_access_check():
    require_access = AsyncMock(return_value=None)
    ingest_file = AsyncMock(return_value=_ingest_result())

    with (
        patch.object(attachments, "require_conversation_access", new=require_access),
        patch.object(attachments, "ingest_file", new=ingest_file),
        pytest.raises(HTTPException) as exc_info,
    ):
        await attachments.upload_universal_attachment(
            current_user=_user(),
            conversation_id=" conv-1 ",
            file=_file(),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "conversation_id cannot include leading or trailing whitespace"
    require_access.assert_not_awaited()
    ingest_file.assert_not_awaited()


async def test_universal_upload_rejects_padded_source():
    require_access = AsyncMock(return_value=None)
    ingest_file = AsyncMock(return_value=_ingest_result())

    with (
        patch.object(attachments, "require_conversation_access", new=require_access),
        patch.object(attachments, "ingest_file", new=ingest_file),
        pytest.raises(HTTPException) as exc_info,
    ):
        await attachments.upload_universal_attachment(
            current_user=_user(),
            conversation_id="conv-1",
            source=" chart_png ",
            file=_file(),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "source cannot include leading or trailing whitespace"
    require_access.assert_not_awaited()
    ingest_file.assert_not_awaited()


async def test_universal_upload_rejects_non_string_source():
    require_access = AsyncMock(return_value=None)
    ingest_file = AsyncMock(return_value=_ingest_result())

    with (
        patch.object(attachments, "require_conversation_access", new=require_access),
        patch.object(attachments, "ingest_file", new=ingest_file),
        pytest.raises(HTTPException) as exc_info,
    ):
        await attachments.upload_universal_attachment(
            current_user=_user(),
            conversation_id="conv-1",
            source=123,
            file=_file(),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "source must be a string"
    require_access.assert_not_awaited()
    ingest_file.assert_not_awaited()


async def test_universal_upload_hides_inaccessible_conversation_as_bad_request():
    require_access = AsyncMock(side_effect=HTTPException(status_code=404, detail="Conversation not found"))
    ingest_file = AsyncMock(return_value=_ingest_result())

    with (
        patch.object(attachments, "require_attachment_upload_access", new=require_access),
        patch.object(attachments, "ingest_file", new=ingest_file),
        pytest.raises(HTTPException) as exc_info,
    ):
        await attachments.upload_universal_attachment(
            current_user=_user(),
            conversation_id="conv-1",
            file=_file(),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "conversation_id not found: conv-1"
    ingest_file.assert_not_awaited()


def _s3_service_for_download(payload: bytes):
    s3 = AsyncMock()
    s3.download_file = AsyncMock(return_value=payload)
    return s3


async def test_html_download_forces_attachment_disposition_and_nosniff():
    """User-uploaded HTML must never render inline — the browser would execute
    any scripts in the document, opening an XSS surface. Force
    ``Content-Disposition: attachment`` and set ``X-Content-Type-Options:
    nosniff`` so a misdeclared MIME type cannot be sniffed back into HTML.
    """
    metadata = {
        "original_name": "evil.html",
        "s3_key": "attachments/agent/conv/evil.html",
    }
    s3_service = _s3_service_for_download(b"<script>alert(1)</script>")

    with (
        patch.object(attachments, "get_authorized_attachment_metadata", new=AsyncMock(return_value=metadata)),
        patch("agentflow_core.storage.s3_service.get_s3_service", lambda _tenant: s3_service),
        patch("agentflow_core.app.endpoints.attachments.get_s3_service", lambda _tenant: s3_service),
    ):
        response = await attachments.download_universal_attachment(file_id="file-html", current_user=_user())

    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment;"), disposition
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-content-type-options"] == "nosniff"


async def test_non_html_download_keeps_inline_disposition_and_nosniff():
    """Non-HTML downloads keep inline rendering (PDFs/images preview in the
    browser), but ``X-Content-Type-Options: nosniff`` is set on every
    response so the browser never upgrades a misdeclared content type."""
    metadata = {
        "original_name": "report.pdf",
        "s3_key": "attachments/agent/conv/report.pdf",
    }
    s3_service = _s3_service_for_download(b"%PDF-1.4 ...")
    authorize = AsyncMock(return_value=metadata)
    message_id = RealTestDataFactory.create_unique_id("destination-message")

    with (
        patch.object(attachments, "get_authorized_attachment_metadata", new=authorize),
        patch("agentflow_core.storage.s3_service.get_s3_service", lambda _tenant: s3_service),
        patch("agentflow_core.app.endpoints.attachments.get_s3_service", lambda _tenant: s3_service),
    ):
        user = _user()
        response = await attachments.download_universal_attachment(
            file_id="file-pdf",
            message_id=message_id,
            current_user=user,
        )

    disposition = response.headers["content-disposition"]
    assert disposition.startswith("inline;"), disposition
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    authorize.assert_awaited_once_with(
        "file-pdf",
        user,
        reference_message_id=message_id,
    )


async def test_download_with_artifact_id_preserves_query_value_for_authorization():
    user = _user()
    authorize = AsyncMock(side_effect=HTTPException(status_code=400, detail="artifact_id cannot contain whitespace"))

    with (
        patch.object(attachments, "require_attachment_access_via_artifact", new=authorize),
        pytest.raises(HTTPException) as exc_info,
    ):
        await attachments.download_universal_attachment(
            file_id="file-audio",
            artifact_id=" art_1 ",
            current_user=user,
        )

    assert exc_info.value.status_code == 400
    authorize.assert_awaited_once_with(file_id="file-audio", artifact_id=" art_1 ", current_user=user)


async def test_universal_content_passes_message_reference_to_document_authorization():
    user = _user()
    file_id = RealTestDataFactory.create_uuid()
    message_id = RealTestDataFactory.create_unique_id("destination-message")
    get_document = AsyncMock(return_value={"filename": "notes.txt", "content": "hello"})

    with patch.object(attachments, "get_attachment_document_view", new=get_document):
        response = await attachments.get_universal_attachment_content(
            current_user=user,
            file_id=file_id,
            message_id=message_id,
        )

    assert response == {"filename": "notes.txt", "content": "hello"}
    get_document.assert_awaited_once_with(
        current_user=user,
        file_id=file_id,
        artifact_id=None,
        reference_message_id=message_id,
    )
