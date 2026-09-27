from datetime import datetime, timezone

from fastapi import Request
import pytest

from app.endpoints.knowledge_bases import list_get as list_get_endpoint
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_estimate_document_characters_prefers_indexed_text_size_for_binary_documents() -> None:
    assert (
        list_get_endpoint._estimate_document_characters(
            {
                "chunk_count": 12,
                "metadata_file_size": 5_000_000,
                "indexed_size_bytes": 1234,
                "source_type": "pdf",
                "content_type": "application/pdf",
            },
            size_bytes=5_000_000,
        )
        == 1234
    )


def test_estimate_document_characters_falls_back_to_chunk_count_for_binary_documents() -> None:
    assert (
        list_get_endpoint._estimate_document_characters(
            {
                "chunk_count": 12,
                "metadata_file_size": 5_000_000,
                "source_type": "pdf",
                "content_type": "application/pdf",
            },
            size_bytes=5_000_000,
        )
        == 6000
    )


def _auth_user(tenant_name: str = "syncly") -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|test"), email="test@example.com", tenant_name=tenant_name
    )


class _FakeWebsiteVectorDB:
    async def list_documents(self) -> list[dict]:
        now = datetime(2026, 5, 5, tzinfo=timezone.utc)
        return [
            {
                "document_id": "https://github.com/",
                "source_file": "https://github.com/",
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
    def __init__(self, kb_id: str) -> None:
        self.id = kb_id
        self.chunk_size = 1000
        self.created_by_user_id = canonical_test_user_id("auth0|creator")
        self.is_public = True
        self.source_paths: list[str] = []
        self.source_type = "website"
        self.vector_db = _FakeWebsiteVectorDB()
        self.vector_db_type = "pgvector"
        self._initialized = True

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": "Public Documentation",
            "defaults": {"should_not_leak": True},
        }

    async def get_stats(self) -> dict:
        now = datetime(2026, 5, 5, tzinfo=timezone.utc)
        return {
            "created_at": now,
            "updated_at": now,
            "total_chunks": 3,
        }


class _FakeUploadedWebsiteVectorDB:
    async def list_documents(self) -> list[dict]:
        now = datetime(2026, 5, 5, tzinfo=timezone.utc)
        return [
            {
                "document_id": "doc-upload",
                "source_file": "uploads/report.md",
                "s3_key": "knowledge_bases/kb-id/report.md",
                "file_hash": "upload-hash",
                "chunk_count": 2,
                "metadata_file_size": 2048,
                "content_type": "text/markdown",
                "created_at": now,
                "updated_at": now,
            }
        ]


class _FakeUploadedWebsiteKB(_FakeWebsiteKB):
    def __init__(self, kb_id: str) -> None:
        super().__init__(kb_id)
        self.vector_db = _FakeUploadedWebsiteVectorDB()


class _FakeLegacyWebsiteKB:
    def __init__(self, kb_id: str) -> None:
        self.id = kb_id
        self.chunk_size = 1000
        self.created_by_user_id = canonical_test_user_id("auth0|creator")
        self.is_public = True
        self.source_paths = ["https://github.com/"]
        self.source_type = "website"
        self.vector_db_type = "legacy"
        self._initialized = False

    def to_dict(self) -> dict:
        return {"id": self.id, "name": "Legacy Website Index", "defaults": {"should_not_leak": True}}

    async def get_stats(self) -> dict:
        now = datetime(2026, 5, 5, tzinfo=timezone.utc)
        return {"created_at": now, "updated_at": now, "total_chunks": 0}


class _FakeDatabase:
    def __init__(self, agents_by_kb: dict[str, list[str]]) -> None:
        self._agents_by_kb = agents_by_kb

    async def get_agent_names_by_kb(self, _kb_ids: list[str]) -> dict[str, list[str]]:
        return self._agents_by_kb


@pytest.mark.asyncio
async def test_get_knowledge_base_uses_indexed_website_metadata_for_file_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb_id = "d4e5f6a7-b8c9-0123-defa-345678901234"
    kb = _FakeWebsiteKB(kb_id)

    async def fake_get_authorized_kb_from_database(_id: str, _current_user, **_kwargs) -> _FakeWebsiteKB:
        return kb

    async def fake_ensure_kb_connected(_kb: _FakeWebsiteKB) -> None:
        return None

    async def fake_get_database() -> _FakeDatabase:
        return _FakeDatabase({kb_id: ["MainAgent"]})

    monkeypatch.setattr(list_get_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)
    monkeypatch.setattr(list_get_endpoint, "ensure_kb_connected", fake_ensure_kb_connected)
    monkeypatch.setattr(list_get_endpoint, "get_database", fake_get_database)

    response = await list_get_endpoint.get_knowledge_base(
        request=Request({"type": "http", "headers": []}), id=kb_id, current_user=_auth_user()
    )

    assert "defaults" not in response
    assert response["file_count"] == 1
    assert response["processing_stats"]["total_characters"] == 1234
    assert response["processing_stats"]["total_words"] == 246
    assert response["files"] == [
        {
            "filename": "github.com",
            "display_name": "github.com",
            "filepath": "https://github.com/",
            "document_id": "https://github.com/",
            "viewer_locator": {
                "source": "knowledge_base",
                "kb_id": kb_id,
                "document_id": "https://github.com/",
            },
            "s3_key": None,
            "file_hash": "website-hash",
            "chunk_count": 3,
            "size_bytes": 1234,
            "file_type": "HTML",
            "media_type": "text/plain",
            "source_type": "website",
        }
    ]


@pytest.mark.asyncio
async def test_get_knowledge_base_source_path_fallback_includes_canonical_media_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb_id = "d4e5f6a7-b8c9-0123-defa-345678901234"
    kb = _FakeLegacyWebsiteKB(kb_id)

    async def fake_get_authorized_kb_from_database(_id: str, _current_user, **_kwargs) -> _FakeLegacyWebsiteKB:
        return kb

    async def fake_ensure_kb_connected(_kb: _FakeLegacyWebsiteKB) -> None:
        return None

    def fake_get_file_metadata(_file_path: str) -> dict:
        return {
            "filename": "github.com",
            "filepath": "https://github.com/",
            "size_bytes": 0,
            "size_mb": 0.0,
            "file_type": "unknown",
            "processing_status": "missing",
        }

    async def fake_get_database() -> _FakeDatabase:
        return _FakeDatabase({kb_id: ["MainAgent"]})

    monkeypatch.setattr(list_get_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)
    monkeypatch.setattr(list_get_endpoint, "ensure_kb_connected", fake_ensure_kb_connected)
    monkeypatch.setattr(list_get_endpoint, "get_file_metadata", fake_get_file_metadata)
    monkeypatch.setattr(list_get_endpoint, "get_database", fake_get_database)

    response = await list_get_endpoint.get_knowledge_base(
        request=Request({"type": "http", "headers": []}), id=kb_id, current_user=_auth_user()
    )

    assert response["files"] == [
        {
            "filename": "github.com",
            "filepath": "https://github.com/",
            "size_bytes": 0,
            "size_mb": 0.0,
            "file_type": "HTML",
            "processing_status": "missing",
            "display_name": "github.com",
            "document_id": "https://github.com/",
            "viewer_locator": {
                "source": "knowledge_base",
                "kb_id": kb_id,
                "document_id": "https://github.com/",
            },
            "media_type": "text/plain",
            "source_type": "website",
        }
    ]


@pytest.mark.asyncio
async def test_get_knowledge_base_does_not_apply_website_default_to_uploaded_markdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb_id = "d4e5f6a7-b8c9-0123-defa-345678901234"
    kb = _FakeUploadedWebsiteKB(kb_id)

    async def fake_get_authorized_kb_from_database(_id: str, _current_user, **_kwargs) -> _FakeUploadedWebsiteKB:
        return kb

    async def fake_ensure_kb_connected(_kb: _FakeUploadedWebsiteKB) -> None:
        return None

    async def fake_get_database() -> _FakeDatabase:
        return _FakeDatabase({kb_id: ["MainAgent"]})

    monkeypatch.setattr(list_get_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)
    monkeypatch.setattr(list_get_endpoint, "ensure_kb_connected", fake_ensure_kb_connected)
    monkeypatch.setattr(list_get_endpoint, "get_database", fake_get_database)

    response = await list_get_endpoint.get_knowledge_base(
        request=Request({"type": "http", "headers": []}), id=kb_id, current_user=_auth_user()
    )

    assert response["files"] == [
        {
            "filename": "report.md",
            "display_name": "report.md",
            "filepath": "uploads/report.md",
            "document_id": "doc-upload",
            "viewer_locator": {
                "source": "knowledge_base",
                "kb_id": kb_id,
                "document_id": "doc-upload",
            },
            "s3_key": "knowledge_bases/kb-id/report.md",
            "file_hash": "upload-hash",
            "chunk_count": 2,
            "size_bytes": 2048,
            "file_type": "MD",
            "media_type": "text/markdown",
        }
    ]
