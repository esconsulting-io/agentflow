"""Unit tests for attachment execution helpers."""

import pytest

from framework.execution import attachments as attachments_module

pytestmark = [pytest.mark.unit, pytest.mark.smoke]


@pytest.mark.asyncio
async def test_gather_attachment_contents_returns_empty_for_no_ids():
    assert await attachments_module.gather_attachment_contents(None) == []
    assert await attachments_module.gather_attachment_contents([]) == []


@pytest.mark.asyncio
async def test_gather_attachment_contents_requires_tenant_context(monkeypatch):
    monkeypatch.setattr(attachments_module, "get_tenant_id", lambda: None)

    with pytest.raises(ValueError, match="Tenant context is required"):
        await attachments_module.gather_attachment_contents(["file-1"])


@pytest.mark.asyncio
async def test_gather_attachment_contents_rejects_blank_attachment_id(monkeypatch):
    monkeypatch.setattr(attachments_module, "get_tenant_id", lambda: "tenant-a")

    with pytest.raises(ValueError, match="Attachment IDs cannot be empty"):
        await attachments_module.gather_attachment_contents(["   "])


@pytest.mark.asyncio
async def test_gather_attachment_contents_raises_when_attachment_missing(monkeypatch):
    monkeypatch.setattr(attachments_module, "get_tenant_id", lambda: "tenant-a")

    async def _fake_get_attachment_content(_file_id: str, tenant: str | None = None):  # noqa: ARG001
        return None

    monkeypatch.setattr(attachments_module, "get_attachment_content", _fake_get_attachment_content)

    with pytest.raises(ValueError, match="Attachment not found or unavailable: file-1"):
        await attachments_module.gather_attachment_contents(["file-1"])


@pytest.mark.asyncio
async def test_gather_attachment_contents_fetches_with_tenant_context(monkeypatch):
    monkeypatch.setattr(attachments_module, "get_tenant_id", lambda: "tenant-a")
    seen: list[tuple[str, str | None]] = []

    async def _fake_get_attachment_content(file_id: str, tenant: str | None = None):
        seen.append((file_id, tenant))
        return {
            "metadata": {"file_id": file_id, "file_type": ".pdf"},
            "content": {"text": "hello"},
        }

    monkeypatch.setattr(attachments_module, "get_attachment_content", _fake_get_attachment_content)

    result = await attachments_module.gather_attachment_contents([" file-1 "])

    assert seen == [("file-1", "tenant-a")]
    assert len(result) == 1
    assert result[0]["metadata"]["file_id"] == "file-1"
