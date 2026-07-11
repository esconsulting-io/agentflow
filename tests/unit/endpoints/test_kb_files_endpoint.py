from datetime import datetime, timezone

from botocore.exceptions import ClientError
import pytest

from app.endpoints.knowledge_bases import files as files_endpoint
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _auth_user(tenant_name: str = "syncly") -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|test"), email="test@example.com", tenant_name=tenant_name
    )


class _FakeVectorDB:
    async def list_documents(self) -> list[dict]:
        now = datetime(2026, 4, 27, tzinfo=timezone.utc)
        return [
            {
                "document_id": "palantir_competitive_landscape",
                "source_file": "palantir_competitive_landscape.md",
                "s3_key": "knowledge_bases/d4e5f6a7-b8c9-0123-defa-345678901234/palantir_competitive_landscape.md",
                "file_hash": "abc123",
                "chunk_count": 4,
                "metadata_file_size": 2048,
                "created_at": now,
                "updated_at": now,
            }
        ]


class _FakeKB:
    _initialized = True
    vector_db_type = "pgvector"
    source_paths: list[str] = []
    vector_db = _FakeVectorDB()


class _FakeVectorDBWithoutS3Key:
    async def list_documents(self) -> list[dict]:
        now = datetime(2026, 4, 27, tzinfo=timezone.utc)
        return [
            {
                "document_id": "legacy_upload",
                "source_file": None,
                "file_hash": None,
                "chunk_count": 2,
                "created_at": now,
                "updated_at": None,
            }
        ]


class _FakeKBWithoutS3Key:
    _initialized = True
    vector_db_type = "pgvector"
    source_paths: list[str] = []
    vector_db = _FakeVectorDBWithoutS3Key()


class _FakeWebsiteVectorDB:
    async def list_documents(self) -> list[dict]:
        now = datetime(2026, 5, 5, tzinfo=timezone.utc)
        return [
            {
                "document_id": "https://example.com/pricing",
                "source_file": "https://example.com/pricing",
                "s3_key": None,
                "file_hash": "website-hash",
                "chunk_count": 3,
                "content_length": 4096,
                "indexed_size_bytes": 1234,
                "source_type": "website",
                "content_type": "text/html; charset=utf-8",
                "created_at": now,
                "updated_at": now,
            }
        ]


class _FakeWebsiteKB:
    _initialized = True
    vector_db_type = "pgvector"
    source_type = "website"
    source_paths: list[str] = []
    vector_db = _FakeWebsiteVectorDB()


class _MissingS3:
    async def get_file_metadata(self, s3_key: str) -> dict:
        raise ClientError(
            {"Error": {"Code": "404", "Message": "Not Found"}},
            "HeadObject",
        )


class _UnexpectedS3Lookup:
    async def get_file_metadata(self, s3_key: str) -> dict:
        raise AssertionError(f"S3 metadata should not be requested for missing key {s3_key!r}")


@pytest.mark.asyncio
async def test_list_kb_files_tolerates_missing_s3_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_authorized_kb_from_database(_id: str, _current_user) -> _FakeKB:
        return _FakeKB()

    monkeypatch.setattr(files_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)
    monkeypatch.setattr(files_endpoint, "get_s3_service", lambda _tenant: _MissingS3())

    response = await files_endpoint.list_kb_files(
        id="d4e5f6a7-b8c9-0123-defa-345678901234",
        current_user=_auth_user(),
    )

    assert response == [
        {
            "filename": "palantir_competitive_landscape.md",
            "filepath": "palantir_competitive_landscape.md",
            "document_id": "palantir_competitive_landscape",
            "s3_key": "knowledge_bases/d4e5f6a7-b8c9-0123-defa-345678901234/palantir_competitive_landscape.md",
            "file_hash": "abc123",
            "chunk_count": 4,
            "created_at": "2026-04-27T00:00:00+00:00",
            "last_modified": "2026-04-27T00:00:00+00:00",
            "processing_status": "processed",
            "s3_status": "missing",
            "size_bytes": 2048,
            "size_mb": 0.0,
            "file_type": "MD",
        }
    ]


@pytest.mark.asyncio
async def test_list_kb_files_does_not_query_s3_when_document_has_no_s3_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_get_authorized_kb_from_database(_id: str, _current_user) -> _FakeKBWithoutS3Key:
        return _FakeKBWithoutS3Key()

    monkeypatch.setattr(files_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)
    monkeypatch.setattr(files_endpoint, "get_s3_service", lambda _tenant: _UnexpectedS3Lookup())

    response = await files_endpoint.list_kb_files(
        id="d4e5f6a7-b8c9-0123-defa-345678901234",
        current_user=_auth_user(),
    )

    assert response == [
        {
            "filename": "legacy_upload",
            "filepath": "legacy_upload",
            "document_id": "legacy_upload",
            "s3_key": None,
            "file_hash": None,
            "chunk_count": 2,
            "created_at": "2026-04-27T00:00:00+00:00",
            "last_modified": "2026-04-27T00:00:00+00:00",
            "processing_status": "processed",
            "s3_status": "processed",
            "size_bytes": 0,
            "size_mb": 0.0,
            "file_type": "UNKNOWN",
        }
    ]


@pytest.mark.asyncio
async def test_list_kb_files_uses_indexed_website_metadata_when_s3_is_not_applicable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_get_authorized_kb_from_database(_id: str, _current_user) -> _FakeWebsiteKB:
        return _FakeWebsiteKB()

    monkeypatch.setattr(files_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)
    monkeypatch.setattr(files_endpoint, "get_s3_service", lambda _tenant: _UnexpectedS3Lookup())

    response = await files_endpoint.list_kb_files(
        id="d4e5f6a7-b8c9-0123-defa-345678901234",
        current_user=_auth_user(),
    )

    assert response == [
        {
            "filename": "pricing",
            "filepath": "https://example.com/pricing",
            "document_id": "https://example.com/pricing",
            "s3_key": None,
            "file_hash": "website-hash",
            "chunk_count": 3,
            "created_at": "2026-05-05T00:00:00+00:00",
            "last_modified": "2026-05-05T00:00:00+00:00",
            "processing_status": "processed",
            "s3_status": "processed",
            "size_bytes": 1234,
            "size_mb": 0.0,
            "file_type": "HTML",
            "source_type": "website",
        }
    ]
