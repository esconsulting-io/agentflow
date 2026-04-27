from datetime import datetime, timezone

from botocore.exceptions import ClientError
import pytest

from app.endpoints.knowledge_bases import files as files_endpoint
from framework.middleware.auth0_middleware import Auth0User

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _auth_user(tenant_name: str = "syncly") -> Auth0User:
    return Auth0User(auth0_user_id="auth0|test", email="test@example.com", tenant_name=tenant_name)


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
                "created_at": now,
                "updated_at": now,
            }
        ]


class _FakeKB:
    _initialized = True
    vector_db_type = "pgvector"
    source_paths: list[str] = []
    vector_db = _FakeVectorDB()


class _MissingS3:
    async def get_file_metadata(self, s3_key: str) -> dict:
        raise ClientError(
            {"Error": {"Code": "404", "Message": "Not Found"}},
            "HeadObject",
        )


@pytest.mark.asyncio
async def test_list_kb_files_tolerates_missing_s3_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_kb_from_database(_id: str) -> _FakeKB:
        return _FakeKB()

    monkeypatch.setattr(files_endpoint, "get_kb_from_database", fake_get_kb_from_database)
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
            "size_bytes": 0,
            "size_mb": 0.0,
            "file_type": "MD",
        }
    ]
