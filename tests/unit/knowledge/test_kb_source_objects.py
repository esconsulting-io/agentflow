"""Exact-contract tests for authoritative KB source-object reads."""

from __future__ import annotations

from typing import Any

from botocore.exceptions import ClientError
import pytest

from framework.knowledge.kb_source_objects import (
    KBSourceObjectIntegrityError,
    KBSourceObjectStoreError,
    KBSourceObjectTooLargeError,
    read_kb_source_object,
    validate_kb_source_object_key,
)


class _SourceStore:
    def __init__(self, *, content: bytes = b"source", size: int | None = None, error_code: str | None = None) -> None:
        self.content = content
        self.size = len(content) if size is None else size
        self.error_code = error_code
        self.downloaded = False

    async def get_file_metadata(self, _s3_key: str) -> dict[str, Any]:
        if self.error_code:
            raise ClientError({"Error": {"Code": self.error_code, "Message": "failed"}}, "HeadObject")
        return {
            "size": self.size,
            "last_modified": "2026-07-14T12:00:00Z",
            "content_type": "text/plain",
        }

    async def download_file(self, _s3_key: str, return_content: bool = False) -> bytes:
        assert return_content is True
        self.downloaded = True
        return self.content


@pytest.mark.parametrize("value", [None, "", " padded", "padded "])
def test_validate_kb_source_object_key_rejects_missing_or_padded_values(value: str | None) -> None:
    with pytest.raises(ValueError, match="non-empty, trimmed"):
        validate_kb_source_object_key(value)


@pytest.mark.asyncio
async def test_read_kb_source_object_returns_authoritative_bytes_and_metadata() -> None:
    store = _SourceStore(content=b"canonical source")

    result = await read_kb_source_object(
        tenant_id="tenant-one",
        kb_id="kb-one",
        document_id="document-one",
        s3_key="knowledge_bases/kb-one/document-one.txt",
        s3_service_factory=lambda tenant: store if tenant == "tenant-one" else None,
    )

    assert result.content == b"canonical source"
    assert result.size == len(b"canonical source")
    assert result.content_type == "text/plain"
    assert store.downloaded is True


@pytest.mark.asyncio
async def test_read_kb_source_object_reports_missing_key_without_opening_s3() -> None:
    with pytest.raises(KBSourceObjectIntegrityError, match="missing_key") as exc_info:
        await read_kb_source_object(
            tenant_id="tenant-one",
            kb_id="kb-one",
            document_id="document-one",
            s3_key=None,
            s3_service_factory=lambda _tenant: (_ for _ in ()).throw(AssertionError("S3 must not be opened")),
        )

    assert exc_info.value.reason == "missing_key"


@pytest.mark.asyncio
async def test_read_kb_source_object_reports_missing_object_without_reconstruction() -> None:
    store = _SourceStore(error_code="NoSuchKey")

    with pytest.raises(KBSourceObjectIntegrityError, match="missing_object") as exc_info:
        await read_kb_source_object(
            tenant_id="tenant-one",
            kb_id="kb-one",
            document_id="document-one",
            s3_key="knowledge_bases/kb-one/document-one.txt",
            s3_service_factory=lambda _tenant: store,
        )

    assert exc_info.value.reason == "missing_object"
    assert store.downloaded is False


@pytest.mark.asyncio
async def test_read_kb_source_object_keeps_store_outages_distinct_from_missing_objects() -> None:
    store = _SourceStore(error_code="AccessDenied")

    with pytest.raises(KBSourceObjectStoreError, match="store unavailable"):
        await read_kb_source_object(
            tenant_id="tenant-one",
            kb_id="kb-one",
            document_id="document-one",
            s3_key="knowledge_bases/kb-one/document-one.txt",
            s3_service_factory=lambda _tenant: store,
        )


@pytest.mark.asyncio
async def test_read_kb_source_object_rejects_oversized_object_before_download() -> None:
    store = _SourceStore(size=101)

    with pytest.raises(KBSourceObjectTooLargeError, match="101 bytes"):
        await read_kb_source_object(
            tenant_id="tenant-one",
            kb_id="kb-one",
            document_id="document-one",
            s3_key="knowledge_bases/kb-one/document-one.txt",
            max_bytes=100,
            s3_service_factory=lambda _tenant: store,
        )

    assert store.downloaded is False
