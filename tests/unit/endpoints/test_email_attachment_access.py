from __future__ import annotations

from typing import Any

from fastapi import HTTPException
import pytest

from app.endpoints import emails
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|email-user"),
        email="email-user@example.com",
        tenant_name="test-tenant",
    )


async def test_email_attachment_resolution_authorizes_before_download(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []
    downloads: list[tuple[str, bool]] = []

    async def _authorized_metadata(file_id: str, current_user: AuthenticatedPrincipal) -> dict[str, Any]:
        calls.append((file_id, current_user.user_id))
        return {"s3_key": "attachments/file.txt", "original_name": "source.txt"}

    class _S3:
        async def download_file(self, key: str, return_content: bool = False) -> bytes:
            downloads.append((key, return_content))
            return b"hello"

    monkeypatch.setattr(emails, "get_authorized_attachment_metadata", _authorized_metadata)
    monkeypatch.setattr(emails, "get_s3_service", lambda _tenant: _S3())

    resolved = await emails._resolve_attachments_for_graphql([emails.EmailAttachmentRef(file_id="file-1")], _user())

    assert calls == [("file-1", canonical_test_user_id("auth0|email-user"))]
    assert downloads == [("attachments/file.txt", True)]
    assert resolved == [
        {
            "fileId": "file-1",
            "name": "source.txt",
            "contentType": "text/plain",
            "contentBase64": "aGVsbG8=",
        }
    ]


async def test_email_attachment_resolution_does_not_download_unauthorized_attachment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s3_requested = False

    async def _authorized_metadata(_file_id: str, _current_user: AuthenticatedPrincipal) -> dict[str, Any]:
        raise HTTPException(status_code=404, detail="Attachment not found")

    def _get_s3_service(_tenant: str) -> Any:
        nonlocal s3_requested
        s3_requested = True
        raise AssertionError("S3 should not be touched before authorization")

    monkeypatch.setattr(emails, "get_authorized_attachment_metadata", _authorized_metadata)
    monkeypatch.setattr(emails, "get_s3_service", _get_s3_service)

    with pytest.raises(HTTPException) as exc_info:
        await emails._resolve_attachments_for_graphql([emails.EmailAttachmentRef(file_id="file-1")], _user())

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Attachment file-1 not found"
    assert s3_requested is False
