from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from fastapi import Request
import pytest

from app.api_errors import ApiError
from app.endpoints.knowledge_bases import refresh as refresh_endpoint
from config.settings import DEFAULT_EMBEDDING_MODEL
from framework.budget.providers import tenant_budget_context
from framework.knowledge import refresh
from framework.knowledge.kb_config import KnowledgeBaseSettings
from tests.fixtures.batch_jobs import make_batch_job_ownership
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _auth_user(tenant_name: str):
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|refresh-test"),
        email="refresh@example.com",
        tenant_name=tenant_name,
    )


class _FakeVectorDB:
    def __init__(self, document_count: int, count_error: Exception | None = None) -> None:
        self.document_count_value = document_count
        self.count_error = count_error
        self.cache_fingerprint: str | None = None

    async def document_count(self) -> int:
        if self.count_error is not None:
            raise self.count_error
        return self.document_count_value

    async def cache_fingerprints(self) -> set[str]:
        return {self.cache_fingerprint} if self.cache_fingerprint else set()


class _FakeWebsiteKB:
    def __init__(self, *, document_count: int = 2, build_error: Exception | None = None) -> None:
        self.id = str(uuid4())
        self.settings = KnowledgeBaseSettings(
            source_type="website",
            source_paths=["https://example.com"],
            chunk_size=500,
            overlap_percentage=0.15,
            chunking_strategy="recursive",
            embedding_model=DEFAULT_EMBEDDING_MODEL,
            source_config={"website": {"needs_refresh": False}},
        )
        self.kb_metadata = {}
        self.persisted_cache_fingerprint: str | None = None
        self._initialized = True
        self._last_build_chunk_count: int | None = document_count
        self._source = SimpleNamespace(crawl_errors=[])
        self.vector_db = _FakeVectorDB(document_count)
        self.build_error = build_error
        self.last_force_rebuild: bool | None = None

    @property
    def source_type(self) -> str:
        return self.settings.source_type

    @property
    def source_paths(self) -> list[str]:
        return self.settings.source_paths

    @property
    def source_config(self) -> dict:
        return self.settings.source_config

    @source_config.setter
    def source_config(self, value: dict) -> None:
        self.settings.source_config = value

    async def adopt_tenant_embedding_model(self) -> None:
        return None

    async def initialize(self) -> None:
        self._initialized = True

    async def build_or_load(
        self, *, force_rebuild: bool = False, allow_partial_website_crawl: bool = False
    ) -> set[str]:
        self.last_force_rebuild = force_rebuild
        if self.build_error is not None:
            raise self.build_error
        return {"doc-a", "doc-b"}


@pytest.fixture(autouse=True)
def row_writes(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Record the refresh's targeted row writes against a row whose settings did not change."""
    writes: list[dict] = []

    async def write_row(_session, _kb_id: str, changes, *, expected_updated_at) -> object:  # noqa: ANN001
        assert expected_updated_at is None
        writes.append(dict(changes({"cache_fingerprint": None})))
        return object()

    @asynccontextmanager
    async def session() -> AsyncIterator[AsyncMock]:
        yield AsyncMock()

    monkeypatch.setattr(refresh, "update_knowledge_base_row_in_session", write_row)
    monkeypatch.setattr(refresh, "get_async_session", session)
    return writes


def _job(job_id: str, *, tenant_id: str = "tenant-a", kb_id: str | None = None, status: str = "queued") -> dict:
    return {
        "id": job_id,
        "status": status,
        "processed_items": 0,
        "total_items": 1,
        "metadata": {
            "operation": refresh.KB_REFRESH_OPERATION,
            "tenant_id": tenant_id,
            "config": {"kb_id": kb_id or str(uuid4())},
        },
    }


def test_refresh_status_markers_do_not_change_index_fingerprint() -> None:
    kb = _FakeWebsiteKB()
    baseline = refresh.build_kb_cache_fingerprint(kb)
    kb.source_config["processing_status"] = "processing"
    kb.source_config["website"].update(
        {
            "needs_refresh": True,
            "processing_error": "temporary failure",
            "refresh_finalization": {"job_id": str(uuid4())},
            "refresh_required_settings": ["max_crawl_pages"],
            "searchable_index_fingerprint": "old-fingerprint",
            "searchable_index_version": 3,
        }
    )

    assert refresh.build_kb_cache_fingerprint(kb) == baseline


def test_refresh_response_rejects_uuid_constructor_type_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class _UUIDProxyMeta(type):
        def __instancecheck__(cls, value: object) -> bool:
            return isinstance(value, UUID)

    class _UUIDProxy(metaclass=_UUIDProxyMeta):
        def __new__(cls, _value: str) -> UUID:
            raise TypeError("invalid UUID input")

    monkeypatch.setattr(refresh_endpoint, "UUID", _UUIDProxy)

    with pytest.raises(ApiError) as exc_info:
        refresh_endpoint._strict_job_uuid(
            {"id": "00000000-0000-0000-0000-000000000001"}, kind=refresh_endpoint._REFRESH_KIND
        )

    assert exc_info.value.status_code == 500
    assert exc_info.value.body.code == "refresh_invalid_state"
    assert exc_info.value.body.message == "Refresh job has an invalid job ID"


@pytest.mark.asyncio
async def test_failed_refresh_redacts_error_and_keeps_existing_index(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = _FakeWebsiteKB(build_error=RuntimeError("crawl failed api_key=fixture-secret-value-123456789"))
    failed: list[str] = []
    persisted: list[dict[str, object]] = []

    monkeypatch.setattr(refresh, "set_current_tenant", lambda _tenant: None)
    monkeypatch.setattr(refresh.KnowledgeBase, "load_from_database", AsyncMock(return_value=kb))

    async def mark_failed(ownership: SimpleNamespace, error: str) -> bool:
        assert ownership.job_id == "job-2"
        failed.append(error)
        return True

    async def persist_status(_kb: object, **kwargs: object) -> None:
        persisted.append(kwargs)

    monkeypatch.setattr(refresh, "mark_failed", mark_failed)
    monkeypatch.setattr(refresh, "_persist_website_status", persist_status)

    before = await kb.vector_db.document_count()
    await refresh.process_kb_refresh_job(
        ownership=make_batch_job_ownership("job-2"),
        request_payload={"kb_id": kb.id},
        tenant_id="tenant-a",
    )

    assert await kb.vector_db.document_count() == before
    assert len(failed) == 1
    assert "api_key=[REDACTED]" in failed[0]
    assert "fixture-secret-value" not in failed[0]
    assert persisted[-1] == {
        "status": "failed",
        "error": failed[0],
        "clear_refresh_flags": False,
        "require_refresh_on_failure": False,
    }


@pytest.mark.asyncio
async def test_successful_rebuild_does_not_recount_published_index() -> None:
    kb = _FakeWebsiteKB()
    kb.vector_db.count_error = RuntimeError("count query unavailable")

    result = await refresh._refresh_website(kb, force_rebuild=True)

    assert result == {"documents_indexed": 2, "chunks_indexed": 2}


@pytest.mark.asyncio
async def test_published_index_validation_failure_terminalizes_and_requires_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb = _FakeWebsiteKB()
    kb.vector_db.cache_fingerprint = "stale-fingerprint"
    failed: list[str] = []
    persisted: list[dict[str, object]] = []

    monkeypatch.setattr(refresh, "set_current_tenant", lambda _tenant: None)
    monkeypatch.setattr(refresh.KnowledgeBase, "load_from_database", AsyncMock(return_value=kb))

    async def mark_failed(ownership: SimpleNamespace, error: str) -> bool:
        assert ownership.job_id == "job-validation-failure"
        failed.append(error)
        return True

    async def persist_status(_kb: object, **kwargs: object) -> None:
        persisted.append(kwargs)

    monkeypatch.setattr(refresh, "mark_failed", mark_failed)
    monkeypatch.setattr(refresh, "_persist_website_status", persist_status)

    await refresh.process_kb_refresh_job(
        ownership=make_batch_job_ownership("job-validation-failure"),
        request_payload={"kb_id": kb.id},
        tenant_id="tenant-a",
    )

    assert failed and "fingerprint" in failed[0]
    assert persisted[-1]["status"] == "failed"
    assert persisted[-1]["require_refresh_on_failure"] is True


@pytest.mark.asyncio
async def test_duplicate_refresh_submit_returns_active_durable_job(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(refresh, "get_current_tenant", lambda: "tenant-a")

    class _Result:
        def first(self) -> SimpleNamespace:
            return SimpleNamespace(id="existing-job", status="processing", operation="kb_refresh")

    class _Session:
        def __init__(self) -> None:
            self.calls = 0

        async def execute(self, _statement: object, _params: dict[str, object]) -> _Result:
            self.calls += 1
            return _Result()

        async def commit(self) -> None:
            return None

        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

    session = _Session()
    database = SimpleNamespace(async_session_factory=lambda: session)
    kb = _FakeWebsiteKB()
    monkeypatch.setattr(refresh, "get_database", AsyncMock(return_value=database))
    create_job = AsyncMock()
    monkeypatch.setattr(refresh, "create_job_in_session", create_job)
    persist_status = AsyncMock()
    monkeypatch.setattr(refresh, "write_processing_status", persist_status)

    submission = await refresh.submit_refresh_job(
        kb=kb,
        user_id="user-a",
        tenant_id="tenant-a",
        budget_context=tenant_budget_context("tenant-a"),
    )

    assert submission.job_id == "existing-job"
    assert submission.status == "processing"
    create_job.assert_not_awaited()
    persist_status.assert_not_awaited()
    assert session.calls == 2


@pytest.mark.asyncio
async def test_refresh_submit_route_returns_accepted_durable_job(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = _FakeWebsiteKB()
    job_id = str(uuid4())
    current_user = _auth_user("tenant-a")

    monkeypatch.setattr(refresh_endpoint, "get_authorized_kb_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(
        refresh_endpoint,
        "submit_refresh_job",
        AsyncMock(return_value=refresh.RefreshJobSubmission(job_id=job_id, status="queued")),
    )
    monkeypatch.setattr(
        refresh_endpoint,
        "get_status",
        AsyncMock(return_value=_job(job_id, tenant_id="tenant-a", kb_id=kb.id)),
    )

    response = await refresh_endpoint.refresh_knowledge_base(
        knowledge_base_id=UUID(kb.id),
        request=Request({"type": "http", "headers": []}),
        current_user=current_user,
    )

    assert response.job_id == UUID(job_id)
    assert response.kb_id == UUID(kb.id)
    assert response.status.value == "queued"
    assert response.progress.processed == 0
    assert response.progress.total == 1


def test_submitted_job_readback_rejects_wrong_tenant_job() -> None:
    kb_id = str(uuid4())
    job = _job(str(uuid4()), tenant_id="tenant-b", kb_id=kb_id)

    with pytest.raises(ApiError) as exc_info:
        refresh_endpoint._validated_index_job(
            job, kb_id=kb_id, tenant_id="tenant-a", kind=refresh_endpoint._REFRESH_KIND
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.body.code == "refresh_not_found"
    assert exc_info.value.body.message == "Refresh job not found"


@pytest.mark.asyncio
async def test_failed_status_response_is_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    job_id = str(uuid4())
    kb_id = str(uuid4())
    job = _job(job_id, kb_id=kb_id, status="failed")
    job["error"] = "provider returned api_key=plain-secret and Bearer abcdefghijklmnop"

    response = await refresh_endpoint._index_job_response(job, kb_id=kb_id, kind=refresh_endpoint._REFRESH_KIND)

    assert response.job_id == UUID(job_id)
    assert response.status.value == "failed"
    assert response.error is not None
    assert "plain-secret" not in response.error.message
    assert "Bearer [REDACTED]" in response.error.message
