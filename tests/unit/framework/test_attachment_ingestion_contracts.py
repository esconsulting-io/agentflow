"""Contract tests for strict attachment ingestion/retrieval behavior."""

import base64
from contextlib import asynccontextmanager
from unittest.mock import Mock

import pytest

from framework.attachments import ingestion as ingestion_module
from framework.database.connection import get_current_tenant, set_current_tenant

pytestmark = [pytest.mark.unit, pytest.mark.smoke]


def test_build_attachment_excerpt_normalizes_and_bounds_preview_text():
    text = "  Alpha\n\n beta\t" + ("gamma " * 100)

    excerpt, truncated = ingestion_module.build_attachment_excerpt(text)

    assert excerpt.startswith("Alpha beta gamma")
    assert len(excerpt) <= ingestion_module.ATTACHMENT_EXCERPT_MAX_CHARS
    assert excerpt.endswith("…")
    assert truncated is True


@pytest.mark.asyncio
async def test_ingest_file_persists_the_bounded_excerpt_used_by_hover_reads(monkeypatch, tmp_path):
    source_path = tmp_path / "pricing.txt"
    source_path.write_text("Enterprise pricing and onboarding details. " * 20)
    stored_rows = []

    class _FakeParser:
        async def parse(self, _file_path: str):
            return {
                "text": "Enterprise pricing and onboarding details. " * 20,
                "summary": "Pricing details",
            }

    class _FakeS3:
        async def upload_file(self, *_args, **_kwargs):
            return "attachments/universal/conv-1/pricing.txt"

        async def delete_file(self, _key: str):
            raise AssertionError("successful persistence must not roll back S3")

    class _FakeDb:
        async def create_attachment(self, attachment_data):
            stored_rows.append(attachment_data)
            return attachment_data

    async def _count_tokens(_text: str, model: str | None = None):  # noqa: ARG001
        return 120

    async def _get_database():
        return _FakeDb()

    @asynccontextmanager
    async def _tenant_context(_tenant: str):
        yield

    monkeypatch.setattr(ingestion_module, "get_parser", lambda _path: _FakeParser())
    monkeypatch.setattr(ingestion_module, "count_attachment_tokens", _count_tokens)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3())
    monkeypatch.setattr("framework.database.connection.get_database", _get_database)
    monkeypatch.setattr("framework.database.connection.tenant_context", _tenant_context)

    result = await ingestion_module.ingest_file(
        file_path=str(source_path),
        original_filename="pricing.txt",
        agent_id="universal",
        conversation_id="conv-1",
        tenant="tenant-a",
        uploaded_by_user_id="user-1",
    )

    assert len(result["metadata"]["text_excerpt"]) <= ingestion_module.ATTACHMENT_EXCERPT_MAX_CHARS
    assert result["metadata"]["text_excerpt_truncated"] is True
    assert len(stored_rows) == 1
    assert stored_rows[0].metadata["text_excerpt"] == result["metadata"]["text_excerpt"]
    assert stored_rows[0].metadata["text_excerpt_truncated"] is True


@pytest.mark.asyncio
async def test_count_attachment_tokens_preserves_litellm_exception(monkeypatch):
    class ProviderTokenError(Exception):
        pass

    original = ProviderTokenError("provider unavailable")

    def raise_provider_error(**_kwargs):
        raise original

    class _FakeLiteLLM:
        token_counter = staticmethod(raise_provider_error)

    monkeypatch.setattr(ingestion_module, "litellm", _FakeLiteLLM)
    monkeypatch.setattr(ingestion_module, "is_litellm_exception", lambda exc: exc is original)

    with pytest.raises(ProviderTokenError) as excinfo:
        await ingestion_module.count_attachment_tokens("hello", model="openai/gpt-5.4")

    assert excinfo.value is original


@pytest.mark.asyncio
async def test_ingest_file_requires_tenant():
    with pytest.raises(ValueError, match="tenant is required for attachment ingestion"):
        await ingestion_module.ingest_file(
            file_path="/tmp/does-not-matter.txt",
            original_filename="a.txt",
            agent_id="agent-a",
            conversation_id="conv-a",
            tenant="",
        )


@pytest.mark.asyncio
async def test_get_attachment_content_requires_tenant_context(monkeypatch):
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: None)

    with pytest.raises(ValueError, match="tenant is required to fetch attachment"):
        await ingestion_module.get_attachment_content("file-1")


@pytest.mark.asyncio
async def test_get_attachment_metadata_restores_outer_tenant_context(monkeypatch):
    observed_tenants: list[str | None] = []

    class _FakeDb:
        async def get_attachment(self, _file_id: str):
            observed_tenants.append(get_current_tenant())
            return None

    async def _fake_get_database():
        return _FakeDb()

    monkeypatch.setattr("framework.database.connection.get_database", _fake_get_database)

    set_current_tenant("outer-tenant")
    try:
        result = await ingestion_module.get_attachment_metadata("file-1", tenant="inner-tenant")
        assert result is None
        assert observed_tenants == ["inner-tenant"]
        assert get_current_tenant() == "outer-tenant"
    finally:
        set_current_tenant(None)


@pytest.mark.asyncio
async def test_get_attachment_metadata_rejects_padded_file_id_before_database(monkeypatch):
    async def _fake_get_database():
        raise AssertionError("database lookup should not run for padded file_id")

    monkeypatch.setattr("framework.database.connection.get_database", _fake_get_database)

    with pytest.raises(ValueError, match="file_id cannot contain surrounding whitespace"):
        await ingestion_module.get_attachment_metadata(" file-1 ", tenant="tenant-a")


@pytest.mark.asyncio
async def test_get_attachment_metadata_includes_content_type(monkeypatch):
    class _Attachment:
        id = "file-1"
        filename = "briefing.mp3"
        file_type = ".mp3"
        file_size = 4096
        content_type = "audio/mpeg"
        conversation_id = "conv-1"
        metadata = {
            "text_excerpt": "Quarterly security review findings.",
            "text_excerpt_truncated": False,
        }
        uploaded_at = None
        file_path = "attachments/file-1_briefing.mp3"

    class _FakeDb:
        async def get_attachment(self, _file_id: str):
            return _Attachment()

    async def _fake_get_database():
        return _FakeDb()

    monkeypatch.setattr("framework.database.connection.get_database", _fake_get_database)

    result = await ingestion_module.get_attachment_metadata("file-1", tenant="tenant-a")

    assert result is not None
    assert result["file_type"] == ".mp3"
    assert result["content_type"] == "audio/mpeg"
    assert result["text_excerpt"] == "Quarterly security review findings."
    assert result["text_excerpt_truncated"] is False


@pytest.mark.asyncio
async def test_get_attachment_content_rejects_padded_file_id_before_metadata(monkeypatch):
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: "tenant-a")

    async def _fake_get_attachment_metadata(_file_id: str, tenant: str | None = None):  # noqa: ARG001
        raise AssertionError("metadata lookup should not run for padded file_id")

    monkeypatch.setattr(ingestion_module, "get_attachment_metadata", _fake_get_attachment_metadata)

    with pytest.raises(ValueError, match="file_id cannot contain surrounding whitespace"):
        await ingestion_module.get_attachment_content(" file-1 ")


@pytest.mark.asyncio
async def test_get_attachment_content_requires_s3_key(monkeypatch):
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: "tenant-a")

    async def _fake_get_attachment_metadata(file_id: str, tenant: str | None = None):  # noqa: ARG001
        return {"file_id": file_id, "original_name": "a.txt", "file_type": ".txt"}

    monkeypatch.setattr(ingestion_module, "get_attachment_metadata", _fake_get_attachment_metadata)

    with pytest.raises(ValueError, match="has no S3 key"):
        await ingestion_module.get_attachment_content("file-1")


@pytest.mark.asyncio
async def test_get_attachment_content_rejects_mismatched_prefetched_metadata(monkeypatch):
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: "tenant-a")

    def _get_s3_service(_tenant: str):
        raise AssertionError("S3 should not be touched for mismatched metadata")

    monkeypatch.setattr(ingestion_module, "get_s3_service", _get_s3_service)

    with pytest.raises(ValueError, match="Provided metadata does not match attachment file-1"):
        await ingestion_module.get_attachment_content(
            "file-1",
            metadata={"file_id": "file-2", "s3_key": "attachments/file-2.png"},
        )


@pytest.mark.asyncio
async def test_get_attachment_content_raises_on_s3_read_failure(monkeypatch):
    file_id = "file-password-secret"
    tenant = "tenant-password-secret"
    s3_key = "attachments/password-secret"
    log_error = Mock()
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: tenant)

    async def _fake_get_attachment_metadata(file_id: str, tenant: str | None = None):  # noqa: ARG001
        return {"file_id": file_id, "s3_key": s3_key}

    class _FakeS3Service:
        async def download_file(self, _s3_key: str):
            raise RuntimeError("api_key=provider-secret")

    monkeypatch.setattr(ingestion_module, "get_attachment_metadata", _fake_get_attachment_metadata)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3Service())
    monkeypatch.setattr(ingestion_module.logger, "error", log_error)

    with pytest.raises(RuntimeError, match=f"Failed to read attachment content for {file_id}"):
        await ingestion_module.get_attachment_content(file_id)

    log_error.assert_called_once_with(
        "Attachment content retrieval from S3 failed",
        event="attachment.content.read_failed",
        data={"include_vision_image": False},
        exc_info=True,
    )
    logged = repr(log_error.call_args)
    assert file_id not in logged
    assert tenant not in logged
    assert s3_key not in logged
    assert "provider-secret" not in logged


@pytest.mark.asyncio
async def test_get_attachment_content_success_even_if_cleanup_fails(monkeypatch):
    file_id = "file-password-secret"
    temp_file_path = "/tmp/password-secret.txt"
    log_info = Mock()
    log_warning = Mock()
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: "tenant-password-secret")

    async def _fake_get_attachment_metadata(file_id: str, tenant: str | None = None):  # noqa: ARG001
        return {"file_id": file_id, "s3_key": "attachments/key", "original_name": "a.txt"}

    class _FakeS3Service:
        async def download_file(self, _s3_key: str):
            return temp_file_path

    class _FakeParser:
        async def parse(self, _file_path: str):
            return {"text": "hello", "summary": "ok"}

    monkeypatch.setattr(ingestion_module, "get_attachment_metadata", _fake_get_attachment_metadata)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3Service())
    monkeypatch.setattr(ingestion_module, "get_parser", lambda _file_path: _FakeParser())
    monkeypatch.setattr(ingestion_module.os, "remove", lambda _path: (_ for _ in ()).throw(OSError("nope")))
    monkeypatch.setattr(ingestion_module.logger, "info", log_info)
    monkeypatch.setattr(ingestion_module.logger, "warning", log_warning)

    payload = await ingestion_module.get_attachment_content(file_id)
    assert payload is not None
    assert payload["content"]["text"] == "hello"
    log_warning.assert_called_once_with(
        "Failed to clean up temporary attachment file",
        event="attachment.content.cleanup_failed",
        exc_info=True,
    )
    log_info.assert_called_once_with(
        "Attachment content retrieved from S3",
        event="attachment.content.retrieved",
        data={"include_vision_image": False, "vision_image_included": False},
    )
    logged = f"{log_warning.call_args!r} {log_info.call_args!r}"
    assert file_id not in logged
    assert temp_file_path not in logged
    assert "password-secret" not in logged


@pytest.mark.asyncio
async def test_get_attachment_content_can_include_transient_vision_payload(monkeypatch, tmp_path):
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: "tenant-a")
    downloaded_path = tmp_path / "file-1.png"
    downloaded_path.write_bytes(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        )
    )

    async def _fake_get_attachment_metadata(file_id: str, tenant: str | None = None):  # noqa: ARG001
        return {
            "file_id": file_id,
            "file_type": ".png",
            "file_path": "/tmp/deleted-upload.png",
            "s3_key": "attachments/file-1.png",
        }

    class _FakeS3Service:
        async def download_file(self, _s3_key: str):
            return str(downloaded_path)

    class _FakeParser:
        async def parse(self, _file_path: str):
            return {"text": "[Image: file-1.png]"}

    monkeypatch.setattr(ingestion_module, "get_attachment_metadata", _fake_get_attachment_metadata)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3Service())
    monkeypatch.setattr(ingestion_module, "get_parser", lambda _file_path: _FakeParser())

    payload = await ingestion_module.get_attachment_content("file-1", include_vision_image=True)

    assert payload is not None
    assert payload["metadata"]["file_path"] == "/tmp/deleted-upload.png"
    assert payload["vision_image"]["url"].startswith("data:image/png;base64,")
    assert payload["vision_image"]["mime_type"] == "image/png"
    assert payload["vision_image"]["detail"] in {"low", "high"}
    assert not downloaded_path.exists()


@pytest.mark.asyncio
async def test_fetch_attachment_bytes_rejects_padded_file_id_before_metadata(monkeypatch):
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: "tenant-a")

    async def _fake_get_attachment_metadata(_file_id: str, tenant: str | None = None):  # noqa: ARG001
        raise AssertionError("metadata lookup should not run for padded file_id")

    monkeypatch.setattr(ingestion_module, "get_attachment_metadata", _fake_get_attachment_metadata)

    with pytest.raises(ValueError, match="file_id cannot contain surrounding whitespace"):
        await ingestion_module.fetch_attachment_bytes(" file-1 ")


@pytest.mark.asyncio
async def test_delete_attachment_requires_tenant_context(monkeypatch):
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: None)

    with pytest.raises(ValueError, match="tenant is required to delete attachment"):
        await ingestion_module.delete_attachment("file-1")


@pytest.mark.asyncio
async def test_delete_attachment_rejects_padded_file_id_before_metadata(monkeypatch):
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: "tenant-a")

    async def _fake_get_attachment_metadata(_file_id: str, tenant: str | None = None):  # noqa: ARG001
        raise AssertionError("metadata lookup should not run for padded file_id")

    monkeypatch.setattr(ingestion_module, "get_attachment_metadata", _fake_get_attachment_metadata)

    with pytest.raises(ValueError, match="file_id cannot contain surrounding whitespace"):
        await ingestion_module.delete_attachment(" file-1 ")


@pytest.mark.asyncio
async def test_delete_attachment_raises_on_s3_delete_failure(monkeypatch):
    monkeypatch.setattr(ingestion_module, "get_tenant_id", lambda: "tenant-a")

    async def _fake_get_attachment_metadata(file_id: str, tenant: str | None = None):  # noqa: ARG001
        return {"file_id": file_id, "s3_key": "attachments/key", "file_path": None}

    class _FakeS3Service:
        async def delete_file(self, _s3_key: str):
            raise RuntimeError("s3 delete failed")

    class _FakeDb:
        async def delete_attachment(self, _file_id: str):
            return True

    async def _fake_get_database():
        return _FakeDb()

    monkeypatch.setattr(ingestion_module, "get_attachment_metadata", _fake_get_attachment_metadata)
    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: _FakeS3Service())
    monkeypatch.setattr("framework.database.connection.get_database", _fake_get_database)

    with pytest.raises(RuntimeError, match="Failed to delete S3 object for attachment file-1"):
        await ingestion_module.delete_attachment("file-1")


@pytest.mark.asyncio
async def test_cleanup_old_attachments_requires_positive_days():
    with pytest.raises(ValueError, match="days must be a positive integer"):
        await ingestion_module.cleanup_old_attachments(days=0, tenant="tenant-a")
