"""Exact-contract tests for authoritative KB source-object reads."""

from __future__ import annotations

from typing import Any

from botocore.exceptions import ClientError
import pytest

from framework.knowledge.kb_source_objects import (
    InvalidKBSourceObjectKeyError,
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
        validate_kb_source_object_key(value, kb_id="kb-one")


@pytest.mark.parametrize(
    ("value", "match"),
    [
        (
            "knowledge_bases/1c5c4f0b-2b6b-4e62-8b35-1d9c7e8a0001/https://syncly.us/contact",
            "must not embed a URL",
        ),
        (
            "knowledge_bases/e77c2245-7eb6-42d1-9b3a-6786e10cdf80//app/uploads/knowledge_bases/Keystone/file.md",
            "empty path segments",
        ),
        (
            "knowledge_bases/kb-one/app/uploads/knowledge_bases/Keystone/file.md",
            "filesystem path",
        ),
        (
            "/app/uploads/knowledge_bases/file.md",
            "filesystem path",
        ),
        (
            "knowledge_bases/kb-one/Users/justinswansburg/Syncly/Agents/agentflow/knowledge_bases/file.md",
            "filesystem path",
        ),
    ],
)
def test_validate_kb_source_object_key_rejects_fabricated_pre_upload_shapes(value: str, match: str) -> None:
    """Live audit shapes: URL-embedded keys and absolute-path leaks must never persist."""
    with pytest.raises(InvalidKBSourceObjectKeyError, match=match):
        validate_kb_source_object_key(value, kb_id=value.split("/")[1] if not value.startswith("/") else "kb-one")


def test_validate_kb_source_object_key_accepts_upload_returned_keys() -> None:
    assert (
        validate_kb_source_object_key(
            "knowledge_bases/1c5c4f0b-2b6b-4e62-8b35-1d9c7e8a0001/65e39fd0ce2880000b819e63334ca1be.txt",
            kb_id="1c5c4f0b-2b6b-4e62-8b35-1d9c7e8a0001",
        )
        == "knowledge_bases/1c5c4f0b-2b6b-4e62-8b35-1d9c7e8a0001/65e39fd0ce2880000b819e63334ca1be.txt"
    )


@pytest.mark.parametrize(
    "value",
    [
        "knowledge_bases/kb-two/document-one.txt",
        "other-prefix/kb-one/document-one.txt",
    ],
)
def test_validate_kb_source_object_key_rejects_keys_outside_owning_kb(value: str) -> None:
    with pytest.raises(InvalidKBSourceObjectKeyError, match="must belong to knowledge_bases/kb-one/"):
        validate_kb_source_object_key(value, kb_id="kb-one")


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
async def test_read_kb_source_object_rejects_foreign_kb_key_without_opening_s3() -> None:
    with pytest.raises(KBSourceObjectIntegrityError, match="invalid_key") as exc_info:
        await read_kb_source_object(
            tenant_id="tenant-one",
            kb_id="kb-one",
            document_id="document-one",
            s3_key="knowledge_bases/kb-two/document-one.txt",
            s3_service_factory=lambda _tenant: (_ for _ in ()).throw(AssertionError("S3 must not be opened")),
        )

    assert exc_info.value.reason == "invalid_key"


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
