"""Unit coverage for KB source-object audit classifications."""

from __future__ import annotations

from botocore.exceptions import ClientError
import pytest

import framework.knowledge.kb_source_object_audit as source_audit


class _SourceStore:
    def __init__(self, error_code: str | None = None) -> None:
        self.error_code = error_code

    async def get_file_metadata(self, _s3_key: str) -> dict[str, int]:
        if self.error_code:
            raise ClientError({"Error": {"Code": self.error_code, "Message": "failed"}}, "HeadObject")
        return {"size": 10}


def _source(
    *,
    source_type: str = "file",
    s3_key: str | None = "knowledge_bases/kb-one/document-one.txt",
    source_key_variants: int = 1,
) -> source_audit._PersistedDocumentSource:
    return source_audit._PersistedDocumentSource(
        kb_id="kb-one",
        document_id="document-one",
        source_file="document-one.txt",
        source_type=source_type,
        s3_key=s3_key,
        source_key_variants=source_key_variants,
    )


@pytest.mark.asyncio
async def test_audit_routes_missing_website_key_to_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        source_audit,
        "get_s3_service",
        lambda _tenant: (_ for _ in ()).throw(AssertionError("missing keys must not reach S3")),
    )

    record = await source_audit._inspect_source(_source(source_type="website", s3_key=None), tenant_id="tenant-one")

    assert record.status == "missing_key"
    assert record.repair_action == "refresh"


@pytest.mark.asyncio
async def test_audit_routes_missing_file_object_to_reingestion(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source_audit, "get_s3_service", lambda _tenant: _SourceStore("NoSuchKey"))

    record = await source_audit._inspect_source(_source(), tenant_id="tenant-one")

    assert record.status == "missing_object"
    assert record.repair_action == "reingest"


@pytest.mark.asyncio
async def test_audit_does_not_misclassify_storage_outage_as_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source_audit, "get_s3_service", lambda _tenant: _SourceStore("AccessDenied"))

    record = await source_audit._inspect_source(_source(source_type="website"), tenant_id="tenant-one")

    assert record.status == "storage_unavailable"
    assert record.repair_action == "retry_audit"


@pytest.mark.asyncio
async def test_audit_rejects_inconsistent_chunk_keys_without_s3_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        source_audit,
        "get_s3_service",
        lambda _tenant: (_ for _ in ()).throw(AssertionError("inconsistent keys must not reach S3")),
    )

    record = await source_audit._inspect_source(_source(source_key_variants=2), tenant_id="tenant-one")

    assert record.status == "inconsistent_keys"
    assert record.repair_action == "reingest"
