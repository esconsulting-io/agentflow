from __future__ import annotations

from typing import Any

import pytest

from framework.attachments import resolve as resolve_module
from framework.exceptions import ToolError

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def test_resolve_file_attachments_requires_context_access_before_download(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []

    monkeypatch.setattr(resolve_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(resolve_module, "get_user_id", lambda: "auth0|owner")
    monkeypatch.setattr(resolve_module, "get_is_tenant_admin", lambda: False)

    async def _metadata(file_id: str) -> dict[str, Any]:
        return {"s3_key": "attachments/file.txt", "original_name": "file.txt", "uploaded_by_user_id": "auth0|owner"}

    class _S3:
        async def download_file(self, key: str, return_content: bool = False) -> bytes:
            calls.append((key, str(return_content)))
            return b"hello"

    monkeypatch.setattr(resolve_module, "get_attachment_metadata", _metadata)
    monkeypatch.setattr(resolve_module, "get_s3_service", lambda _tenant: _S3())

    resolved = await resolve_module.resolve_file_attachments(["file-1"], tool_name="tool")

    assert calls == [("attachments/file.txt", "True")]
    assert resolved[0]["contentBase64"] == "aGVsbG8="


async def test_resolve_file_attachments_does_not_download_unauthorized_attachment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s3_requested = False

    monkeypatch.setattr(resolve_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(resolve_module, "get_user_id", lambda: "auth0|other")
    monkeypatch.setattr(resolve_module, "get_is_tenant_admin", lambda: False)

    async def _metadata(file_id: str) -> dict[str, Any]:
        return {"s3_key": "attachments/file.txt", "original_name": "file.txt", "uploaded_by_user_id": "auth0|owner"}

    def _get_s3_service(_tenant: str) -> Any:
        nonlocal s3_requested
        s3_requested = True
        raise AssertionError("S3 should not be touched for unauthorized attachments")

    monkeypatch.setattr(resolve_module, "get_attachment_metadata", _metadata)
    monkeypatch.setattr(resolve_module, "get_s3_service", _get_s3_service)

    with pytest.raises(ToolError, match="Attachment file-1 not found"):
        await resolve_module.resolve_file_attachments(["file-1"], tool_name="tool")
    assert s3_requested is False
