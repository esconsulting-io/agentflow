"""Focused tests for universal attachment upload ownership checks."""

from __future__ import annotations

from io import BytesIO
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException, UploadFile
import pytest

from app.endpoints import attachments
from framework.middleware.auth0_middleware import Auth0User

pytestmark = [pytest.mark.core, pytest.mark.unit]


def _user() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|u1",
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


@pytest.mark.asyncio
async def test_universal_upload_requires_conversation_access_with_current_user_id():
    require_access = AsyncMock(return_value=None)
    ingest_file = AsyncMock(return_value=_ingest_result())

    with (
        patch.object(attachments, "require_conversation_access", new=require_access),
        patch.object(attachments, "ingest_file", new=ingest_file),
    ):
        response = await attachments.upload_universal_attachment(
            current_user=_user(),
            conversation_id=" conv-1 ",
            file=_file(),
        )

    require_access.assert_awaited_once_with("conv-1", "auth0|u1")
    assert response.file_id == "file-1"


@pytest.mark.asyncio
async def test_universal_upload_hides_inaccessible_conversation_as_bad_request():
    require_access = AsyncMock(side_effect=HTTPException(status_code=404, detail="Conversation not found"))
    ingest_file = AsyncMock(return_value=_ingest_result())

    with (
        patch.object(attachments, "require_conversation_access", new=require_access),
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
