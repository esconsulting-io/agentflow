"""Unit tests for attachment execution helpers."""

import asyncio

import pytest

from framework.execution import attachments as attachments_module

pytestmark = [pytest.mark.unit, pytest.mark.smoke]
FILE_ID = "11111111-1111-4111-8111-111111111111"


@pytest.mark.asyncio
async def test_gather_attachment_contents_returns_empty_for_no_ids():
    assert await attachments_module.gather_attachment_contents(None) == []
    assert await attachments_module.gather_attachment_contents([]) == []


@pytest.mark.asyncio
async def test_gather_attachment_contents_requires_tenant_context(monkeypatch):
    monkeypatch.setattr(attachments_module, "get_tenant_id", lambda: None)

    with pytest.raises(ValueError, match="Tenant context is required"):
        await attachments_module.gather_attachment_contents([FILE_ID])


@pytest.mark.asyncio
async def test_gather_attachment_contents_rejects_blank_attachment_id(monkeypatch):
    monkeypatch.setattr(attachments_module, "get_tenant_id", lambda: "tenant-a")

    with pytest.raises(ValueError, match="Attachment ID cannot include surrounding whitespace"):
        await attachments_module.gather_attachment_contents(["   "])


@pytest.mark.asyncio
async def test_gather_attachment_contents_raises_when_attachment_missing(monkeypatch):
    monkeypatch.setattr(attachments_module, "get_tenant_id", lambda: "tenant-a")

    async def _fake_get_attachment_content(
        _file_id: str,
        tenant: str | None = None,
        *,
        include_vision_image: bool = False,
        metadata: dict[str, object] | None = None,
    ):  # noqa: ARG001
        return None

    monkeypatch.setattr(attachments_module, "get_attachment_content", _fake_get_attachment_content)

    with pytest.raises(ValueError, match=f"Attachment not found or unavailable: {FILE_ID}"):
        await attachments_module.gather_attachment_contents([FILE_ID])


@pytest.mark.asyncio
async def test_gather_attachment_contents_fetches_with_tenant_context(monkeypatch):
    monkeypatch.setattr(attachments_module, "get_tenant_id", lambda: "tenant-a")
    seen: list[tuple[str, str | None, bool]] = []

    async def _fake_get_attachment_content(
        file_id: str,
        tenant: str | None = None,
        *,
        include_vision_image: bool = False,
        metadata: dict[str, object] | None = None,
    ):  # noqa: ARG001
        seen.append((file_id, tenant, include_vision_image))
        return {
            "metadata": {"file_id": file_id, "file_type": ".pdf"},
            "content": {"text": "hello"},
        }

    monkeypatch.setattr(attachments_module, "get_attachment_content", _fake_get_attachment_content)

    result = await attachments_module.gather_attachment_contents([FILE_ID])

    assert seen == [(FILE_ID, "tenant-a", False)]
    assert len(result) == 1
    assert result[0]["metadata"]["file_id"] == FILE_ID


@pytest.mark.asyncio
async def test_gather_attachment_contents_can_request_vision_payload(monkeypatch):
    monkeypatch.setattr(attachments_module, "get_tenant_id", lambda: "tenant-a")
    seen: list[bool] = []

    async def _fake_get_attachment_content(
        file_id: str,
        tenant: str | None = None,
        *,
        include_vision_image: bool = False,
        metadata: dict[str, object] | None = None,
    ):  # noqa: ARG001
        seen.append(include_vision_image)
        return {
            "metadata": {"file_id": file_id, "file_type": ".png"},
            "content": {"text": "hello"},
            "vision_image": {"url": "data:image/png;base64,abc", "detail": "high"},
        }

    monkeypatch.setattr(attachments_module, "get_attachment_content", _fake_get_attachment_content)

    result = await attachments_module.gather_attachment_contents([FILE_ID], include_vision_image=True)

    assert seen == [True]
    assert result[0]["vision_image"]["url"] == "data:image/png;base64,abc"


@pytest.mark.asyncio
async def test_gather_attachment_contents_reuses_authorized_metadata(monkeypatch):
    monkeypatch.setattr(attachments_module, "get_tenant_id", lambda: "tenant-a")
    authorized_metadata = {"file_id": FILE_ID, "file_type": ".png", "s3_key": f"attachments/{FILE_ID}.png"}
    seen: list[dict[str, object] | None] = []

    async def _fake_get_attachment_content(
        file_id: str,
        tenant: str | None = None,
        *,
        include_vision_image: bool = False,
        metadata: dict[str, object] | None = None,
    ):  # noqa: ARG001
        seen.append(metadata)
        return {
            "metadata": metadata or {"file_id": file_id, "file_type": ".png"},
            "content": {"text": "hello"},
        }

    monkeypatch.setattr(attachments_module, "get_attachment_content", _fake_get_attachment_content)

    result = await attachments_module.gather_attachment_contents(
        [FILE_ID],
        authorized_metadata_by_file_id={FILE_ID: authorized_metadata},
    )

    assert seen == [authorized_metadata]
    assert result[0]["metadata"] == authorized_metadata


@pytest.mark.asyncio
async def test_gather_attachment_contents_exposes_unavailable_metadata_without_reparsing(monkeypatch):
    monkeypatch.setattr(attachments_module, "get_tenant_id", lambda: "tenant-a")
    authorized_metadata = {
        "file_id": FILE_ID,
        "file_type": ".txt",
        "processing_status": "unavailable",
        "processing_error": "Parsed content exceeds the automatic context limit.",
    }

    result = await attachments_module.gather_attachment_contents(
        [FILE_ID],
        authorized_metadata_by_file_id={FILE_ID: authorized_metadata},
    )

    assert result == [
        {
            "metadata": authorized_metadata,
            "content": {
                "text": "",
                "structured": None,
                "summary": "Parsed content exceeds the automatic context limit.",
            },
        }
    ]


@pytest.mark.asyncio
async def test_gather_attachment_contents_rejects_padded_attachment_id_before_fetch(monkeypatch):
    monkeypatch.setattr(attachments_module, "get_tenant_id", lambda: "tenant-a")

    async def _fake_get_attachment_content(
        _file_id: str,
        tenant: str | None = None,
        *,
        include_vision_image: bool = False,
        metadata: dict[str, object] | None = None,
    ):  # noqa: ARG001
        raise AssertionError("content fetch should not run for padded attachment IDs")

    monkeypatch.setattr(attachments_module, "get_attachment_content", _fake_get_attachment_content)

    with pytest.raises(ValueError, match="Attachment ID cannot include surrounding whitespace"):
        await attachments_module.gather_attachment_contents([f" {FILE_ID} "])


@pytest.mark.asyncio
async def test_gather_attachment_contents_authorizes_before_content_fetch(monkeypatch):
    monkeypatch.setattr(attachments_module, "get_tenant_id", lambda: "tenant-a")
    calls: list[tuple[str, str]] = []

    async def _authorize(file_id: str) -> None:
        calls.append(("authorize", file_id))

    async def _fake_get_attachment_content(
        file_id: str,
        tenant: str | None = None,
        *,
        include_vision_image: bool = False,
        metadata: dict[str, object] | None = None,
    ):  # noqa: ARG001
        calls.append(("content", file_id))
        return {
            "metadata": {"file_id": file_id, "file_type": ".txt"},
            "content": {"text": "hello"},
        }

    monkeypatch.setattr(attachments_module, "get_attachment_content", _fake_get_attachment_content)

    await attachments_module.gather_attachment_contents([FILE_ID], authorize_file_id=_authorize)

    assert calls == [("authorize", FILE_ID), ("content", FILE_ID)]


@pytest.mark.asyncio
async def test_gather_attachment_contents_does_not_fetch_after_authorization_failure(monkeypatch):
    monkeypatch.setattr(attachments_module, "get_tenant_id", lambda: "tenant-a")

    async def _authorize(_file_id: str) -> None:
        raise PermissionError("denied")

    async def _fake_get_attachment_content(
        _file_id: str,
        tenant: str | None = None,
        *,
        include_vision_image: bool = False,
        metadata: dict[str, object] | None = None,
    ):  # noqa: ARG001
        raise AssertionError("content fetch should not run after authorization failure")

    monkeypatch.setattr(attachments_module, "get_attachment_content", _fake_get_attachment_content)

    with pytest.raises(PermissionError, match="denied"):
        await attachments_module.gather_attachment_contents([FILE_ID], authorize_file_id=_authorize)


@pytest.mark.asyncio
async def test_gather_attachment_contents_propagates_task_cancellation(monkeypatch):
    monkeypatch.setattr(attachments_module, "get_tenant_id", lambda: "tenant-a")

    async def _cancelled(*_args, **_kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(attachments_module, "get_attachment_content", _cancelled)

    with pytest.raises(asyncio.CancelledError):
        await attachments_module.gather_attachment_contents([FILE_ID])
