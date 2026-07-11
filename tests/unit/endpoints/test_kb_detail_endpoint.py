from datetime import datetime, timezone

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
            "name": "Customer Website",
            "defaults": {"should_not_leak": True},
        }

    async def get_stats(self) -> dict:
        now = datetime(2026, 5, 5, tzinfo=timezone.utc)
        return {
            "created_at": now,
            "updated_at": now,
            "total_chunks": 3,
        }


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

    async def fake_get_authorized_kb_from_database(_id: str, _current_user) -> _FakeWebsiteKB:
        return kb

    async def fake_ensure_kb_connected(_kb: _FakeWebsiteKB) -> None:
        return None

    async def fake_get_database() -> _FakeDatabase:
        return _FakeDatabase({kb_id: ["MainAgent"]})

    monkeypatch.setattr(list_get_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)
    monkeypatch.setattr(list_get_endpoint, "ensure_kb_connected", fake_ensure_kb_connected)
    monkeypatch.setattr(list_get_endpoint, "get_database", fake_get_database)

    response = await list_get_endpoint.get_knowledge_base(id=kb_id, current_user=_auth_user())

    assert "defaults" not in response
    assert response["file_count"] == 1
    assert response["processing_stats"]["total_characters"] == 1234
    assert response["processing_stats"]["total_words"] == 246
    assert response["files"] == [
        {
            "filename": "pricing",
            "filepath": "https://example.com/pricing",
            "document_id": "https://example.com/pricing",
            "s3_key": None,
            "file_hash": "website-hash",
            "chunk_count": 3,
            "size_bytes": 1234,
            "file_type": "HTML",
            "source_type": "website",
        }
    ]
