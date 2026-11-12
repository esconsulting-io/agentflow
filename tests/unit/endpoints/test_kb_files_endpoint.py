import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from botocore.exceptions import ClientError
from fastapi import HTTPException
import pytest

from app.endpoints.knowledge_bases import files as files_endpoint, filter as filter_endpoint
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from config.settings import DEFAULT_CONCURRENCY_LIMIT
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _auth_user(tenant_name: str = "contoso") -> AuthenticatedPrincipal:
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
                "indexed_size_bytes": 2048,
                "created_at": now,
                "updated_at": now,
            }
        ]


class _FakeKB:
    id = "d4e5f6a7-b8c9-0123-defa-345678901234"
    vector_db_type = "pgvector"
    source_type = "file"
    source_paths: list[str] = []
    _initialized = True
    vector_db = _FakeVectorDB()


class _FakeVectorDBWithoutS3Key:
    async def list_documents(self) -> list[dict]:
        now = datetime(2026, 4, 27, tzinfo=timezone.utc)
        return [
            {
                "document_id": "legacy_upload",
                "source_file": "uploads/report.md",
                "file_hash": None,
                "chunk_count": 2,
                "created_at": now,
                "updated_at": None,
            }
        ]


class _FakeKBWithoutS3Key:
    id = "d4e5f6a7-b8c9-0123-defa-345678901234"
    vector_db_type = "pgvector"
    source_type = "website"
    source_paths: list[str] = []
    _initialized = True
    vector_db = _FakeVectorDBWithoutS3Key()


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
    id = "d4e5f6a7-b8c9-0123-defa-345678901234"
    vector_db_type = "pgvector"
    source_type = "website"
    source_paths: list[str] = []
    _initialized = True
    vector_db = _FakeWebsiteVectorDB()


class _FakeWebsiteVectorDBWithoutSourceFile:
    async def list_documents(self) -> list[dict]:
        now = datetime(2026, 5, 5, tzinfo=timezone.utc)
        return [
            {
                "document_id": "https://docs.example.com/guide",
                "s3_key": None,
                "file_hash": "website-hash",
                "chunk_count": 3,
                "content_length": 4096,
                "indexed_size_bytes": 1234,
                "created_at": now,
                "updated_at": now,
            }
        ]


class _FakeWebsiteKBWithoutSourceFile:
    id = "d4e5f6a7-b8c9-0123-defa-345678901234"
    vector_db_type = "pgvector"
    source_type = "website"
    source_paths: list[str] = []
    _initialized = True
    vector_db = _FakeWebsiteVectorDBWithoutSourceFile()


class _MissingS3:
    async def get_file_metadata(self, s3_key: str) -> dict:
        raise ClientError(
            {"Error": {"Code": "404", "Message": "Not Found"}},
            "HeadObject",
        )


class _UnexpectedS3Lookup:
    async def get_file_metadata(self, s3_key: str) -> dict:
        raise AssertionError(f"S3 metadata should not be requested for missing key {s3_key!r}")


class _StaticVectorDB:
    def __init__(self, documents: list[dict]) -> None:
        self.documents = documents
        self.list_documents_calls = 0

    async def list_documents(self) -> list[dict]:
        self.list_documents_calls += 1
        return self.documents


def _pgvector_kb(documents: list[dict]):
    vector_db = _StaticVectorDB(documents)
    return (
        SimpleNamespace(
            id="d4e5f6a7-b8c9-0123-defa-345678901234",
            vector_db_type="pgvector",
            source_type="file",
            source_paths=[],
            _initialized=True,
            vector_db=vector_db,
        ),
        vector_db,
    )


@pytest.mark.asyncio
async def test_filter_kb_documents_preserves_filter_pagination_and_response_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    documents = [
        SimpleNamespace(
            id="document-1",
            content="x" * 501,
            metadata={"category": "Support", "sentiment": "negative"},
        ),
        SimpleNamespace(
            id="document-2",
            content="short",
            metadata={"category": "Support", "sentiment": "neutral"},
        ),
    ]

    class _FilterKB:
        id = "d4e5f6a7-b8c9-0123-defa-345678901234"

        def __init__(self) -> None:
            self.calls: list[dict] = []

        async def list_documents(self, **kwargs):
            self.calls.append(kwargs)
            return documents

    kb = _FilterKB()

    async def fake_get_authorized_kb_from_database(_id: str, _current_user, **_kwargs):
        return kb

    monkeypatch.setattr(filter_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)

    request = filter_endpoint.DocumentFilterRequest(
        metadata_filters={"category": "Support"},
        limit=2,
        offset=4,
        sort_by="category",
        sort_order="desc",
    )
    response = await filter_endpoint.filter_kb_documents(
        http_request=SimpleNamespace(),
        request=request,
        knowledge_base_id="d4e5f6a7-b8c9-0123-defa-345678901234",
        current_user=_auth_user(),
    )

    assert kb.calls == [
        {
            "metadata_filters": {"category": "Support"},
            "denied_resource_ids": [],
            "limit": 2,
            "offset": 4,
            "sort_by": "category",
            "sort_order": "desc",
        }
    ]
    assert response.model_dump() == {
        "documents": [
            {
                "id": "document-1",
                "content": f"{'x' * 500}...",
                "content_length": 501,
                "metadata": {"category": "Support", "sentiment": "negative"},
            },
            {
                "id": "document-2",
                "content": "short",
                "content_length": 5,
                "metadata": {"category": "Support", "sentiment": "neutral"},
            },
        ],
        "total_returned": 2,
        "filters_applied": {"category": "Support"},
        "pagination": {"limit": 2, "offset": 4, "has_more": True, "returned": 2},
    }


@pytest.mark.asyncio
async def test_list_kb_files_tolerates_missing_s3_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_authorized_kb_from_database(_id: str, _current_user, **_kwargs) -> _FakeKB:
        return _FakeKB()

    monkeypatch.setattr(files_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)
    monkeypatch.setattr(files_endpoint, "get_s3_service", lambda _tenant: _MissingS3())

    response = await files_endpoint.list_kb_files(
        request=SimpleNamespace(),
        knowledge_base_id="d4e5f6a7-b8c9-0123-defa-345678901234",
        current_user=_auth_user(),
    )

    assert response == [
        {
            "filename": "palantir_competitive_landscape.md",
            "display_name": "palantir_competitive_landscape.md",
            "filepath": "palantir_competitive_landscape.md",
            "document_id": "palantir_competitive_landscape",
            "viewer_locator": {
                "source": "knowledge_base",
                "kb_id": "d4e5f6a7-b8c9-0123-defa-345678901234",
                "document_id": "palantir_competitive_landscape",
            },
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
            "media_type": "text/markdown",
        }
    ]


@pytest.mark.asyncio
async def test_list_kb_files_connects_uninitialized_kb_without_loading_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb, _vector_db = _pgvector_kb([])
    kb._initialized = False
    kb.initialize = AsyncMock()

    async def fake_get_authorized_kb_from_database(_id: str, _current_user, **_kwargs):
        return kb

    monkeypatch.setattr(files_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)
    monkeypatch.setattr(files_endpoint, "get_s3_service", lambda _tenant: _UnexpectedS3Lookup())

    assert (
        await files_endpoint.list_kb_files(
            request=SimpleNamespace(),
            knowledge_base_id="d4e5f6a7-b8c9-0123-defa-345678901234",
            current_user=_auth_user(),
        )
        == []
    )
    kb.initialize.assert_awaited_once_with(load_source=False)


@pytest.mark.asyncio
async def test_list_kb_files_uses_authoritative_persisted_size_without_s3_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 7, 21, tzinfo=timezone.utc)
    documents = [
        {
            "document_id": f"document-{index}",
            "source_file": f"document-{index}.pdf",
            "s3_key": f"knowledge_bases/kb/document-{index}.pdf",
            "metadata_file_size": 2048 + index,
            "indexed_size_bytes": 1024 + index,
            "created_at": now,
            "updated_at": now,
        }
        for index in range(2)
    ]
    kb, vector_db = _pgvector_kb(documents)

    async def fake_get_authorized_kb_from_database(_id: str, _current_user, **_kwargs):
        return kb

    monkeypatch.setattr(files_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)
    monkeypatch.setattr(files_endpoint, "get_s3_service", lambda _tenant: _UnexpectedS3Lookup())

    response = await files_endpoint.list_kb_files(
        request=SimpleNamespace(),
        knowledge_base_id="d4e5f6a7-b8c9-0123-defa-345678901234",
        current_user=_auth_user(),
    )

    assert vector_db.list_documents_calls == 1
    assert [file["size_bytes"] for file in response] == [2048, 2049]
    assert [file["s3_status"] for file in response] == ["uploaded", "uploaded"]


class _TrackingS3:
    def __init__(self, document_count: int) -> None:
        self.active_calls = 0
        self.max_active_calls = 0
        self.requested_keys: list[str] = []
        self.completed_indexes: list[int] = []
        self.started = [asyncio.Event() for _ in range(document_count)]
        self.release = [asyncio.Event() for _ in range(document_count)]
        self.completed = [asyncio.Event() for _ in range(document_count)]

    async def get_file_metadata(self, s3_key: str) -> dict:
        index = int(s3_key.rsplit("-", 1)[1].split(".", 1)[0])
        self.requested_keys.append(s3_key)
        self.active_calls += 1
        self.max_active_calls = max(self.max_active_calls, self.active_calls)
        self.started[index].set()
        try:
            await self.release[index].wait()
            if index == 2:
                raise ClientError(
                    {"Error": {"Code": "404", "Message": "Not Found"}},
                    "HeadObject",
                )
            if index == 5:
                raise OSError("S3 temporarily unavailable")
            return {"size": 10_000 + index}
        finally:
            self.completed_indexes.append(index)
            self.active_calls -= 1
            self.completed[index].set()


@pytest.mark.asyncio
async def test_list_kb_files_bounds_parallel_s3_metadata_and_preserves_order_and_partial_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document_count = DEFAULT_CONCURRENCY_LIMIT + 3
    now = datetime(2026, 7, 21, tzinfo=timezone.utc)
    documents = [
        {
            "document_id": f"document-{index}",
            "source_file": f"document-{index}.pdf",
            "s3_key": f"knowledge_bases/kb/document-{index}.pdf",
            "indexed_size_bytes": 2000 + index,
            "created_at": now,
            "updated_at": now,
        }
        for index in range(document_count)
    ]
    kb, vector_db = _pgvector_kb(documents)
    s3_service = _TrackingS3(document_count)

    async def fake_get_authorized_kb_from_database(_id: str, _current_user, **_kwargs):
        return kb

    monkeypatch.setattr(files_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)
    monkeypatch.setattr(files_endpoint, "get_s3_service", lambda _tenant: s3_service)

    response_task = asyncio.create_task(
        files_endpoint.list_kb_files(
            request=SimpleNamespace(),
            knowledge_base_id="d4e5f6a7-b8c9-0123-defa-345678901234",
            current_user=_auth_user(),
        )
    )

    first_batch = range(DEFAULT_CONCURRENCY_LIMIT)
    await asyncio.wait_for(
        asyncio.gather(*(s3_service.started[index].wait() for index in first_batch)),
        timeout=1,
    )
    assert not s3_service.started[DEFAULT_CONCURRENCY_LIMIT].is_set()
    for index in reversed(first_batch):
        s3_service.release[index].set()
        await s3_service.completed[index].wait()

    remaining = range(DEFAULT_CONCURRENCY_LIMIT, document_count)
    await asyncio.wait_for(
        asyncio.gather(*(s3_service.started[index].wait() for index in remaining)),
        timeout=1,
    )
    for index in reversed(remaining):
        s3_service.release[index].set()
        await s3_service.completed[index].wait()

    response = await response_task

    assert vector_db.list_documents_calls == 1
    assert len(s3_service.requested_keys) == document_count
    assert s3_service.max_active_calls == DEFAULT_CONCURRENCY_LIMIT
    assert s3_service.completed_indexes == [*reversed(first_batch), *reversed(remaining)]
    assert [file["document_id"] for file in response] == [f"document-{index}" for index in range(document_count)]
    assert response[2]["s3_status"] == "missing"
    assert response[2]["size_bytes"] == 2002
    assert response[5]["s3_status"] == "unavailable"
    assert response[5]["size_bytes"] == 2005
    assert response[0]["s3_status"] == "uploaded"
    assert response[0]["size_bytes"] == 10_000


@pytest.mark.asyncio
async def test_list_kb_files_does_not_query_s3_when_document_has_no_s3_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_get_authorized_kb_from_database(_id: str, _current_user, **_kwargs) -> _FakeKBWithoutS3Key:
        return _FakeKBWithoutS3Key()

    monkeypatch.setattr(files_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)
    monkeypatch.setattr(files_endpoint, "get_s3_service", lambda _tenant: _UnexpectedS3Lookup())

    response = await files_endpoint.list_kb_files(
        request=SimpleNamespace(),
        knowledge_base_id="d4e5f6a7-b8c9-0123-defa-345678901234",
        current_user=_auth_user(),
    )

    assert response == [
        {
            "filename": "report.md",
            "display_name": "report.md",
            "filepath": "uploads/report.md",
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
            "file_type": "MD",
            "media_type": "text/markdown",
        }
    ]


@pytest.mark.asyncio
async def test_list_kb_files_uses_indexed_website_metadata_when_s3_is_not_applicable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_get_authorized_kb_from_database(_id: str, _current_user, **_kwargs) -> _FakeWebsiteKB:
        return _FakeWebsiteKB()

    monkeypatch.setattr(files_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)
    monkeypatch.setattr(files_endpoint, "get_s3_service", lambda _tenant: _UnexpectedS3Lookup())

    response = await files_endpoint.list_kb_files(
        request=SimpleNamespace(),
        knowledge_base_id="d4e5f6a7-b8c9-0123-defa-345678901234",
        current_user=_auth_user(),
    )

    assert response == [
        {
            "filename": "github.com",
            "display_name": "github.com",
            "filepath": "https://github.com/",
            "document_id": "https://github.com/",
            "viewer_locator": {
                "source": "knowledge_base",
                "kb_id": "d4e5f6a7-b8c9-0123-defa-345678901234",
                "document_id": "https://github.com/",
            },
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
            "media_type": "text/plain",
            "source_type": "website",
        }
    ]


@pytest.mark.asyncio
async def test_list_kb_files_normalizes_url_only_document_before_deriving_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_get_authorized_kb_from_database(
        _id: str, _current_user, **_kwargs
    ) -> _FakeWebsiteKBWithoutSourceFile:
        return _FakeWebsiteKBWithoutSourceFile()

    monkeypatch.setattr(files_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)
    monkeypatch.setattr(files_endpoint, "get_s3_service", lambda _tenant: _UnexpectedS3Lookup())

    response = await files_endpoint.list_kb_files(
        request=SimpleNamespace(),
        knowledge_base_id="d4e5f6a7-b8c9-0123-defa-345678901234",
        current_user=_auth_user(),
    )

    assert response[0]["file_type"] == "HTML"
    assert response[0]["media_type"] == "text/plain"
    assert response[0]["source_type"] == "website"
    assert "viewer_locator" in response[0]


@pytest.mark.asyncio
async def test_list_kb_files_rejects_non_pgvector_row(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = SimpleNamespace(vector_db_type="faiss", source_paths=["uploads/own.txt"])

    async def fake_get_authorized_kb_from_database(_id: str, _current_user, **_kwargs) -> SimpleNamespace:
        return kb

    monkeypatch.setattr(files_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)

    with pytest.raises(HTTPException) as exc:
        await files_endpoint.list_kb_files(
            request=SimpleNamespace(),
            knowledge_base_id="d4e5f6a7-b8c9-0123-defa-345678901234",
            current_user=_auth_user(),
        )

    assert exc.value.status_code == 500
    assert "unsupported vector_db_type 'faiss'" in exc.value.detail
