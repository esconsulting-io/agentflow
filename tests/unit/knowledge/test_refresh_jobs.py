from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

from fastapi import HTTPException, Request
import pytest

from app.endpoints.knowledge_bases import refresh as refresh_endpoint
from framework.budget import tenant_budget_context
from framework.knowledge import refresh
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
        self.source_type = "website"
        self.source_paths = ["https://example.com"]
        self.chunk_size = 500
        self.overlap_percentage = 0.15
        self.chunking_strategy = "recursive"
        self.vector_db_type = "pgvector"
        self.embedder = None
        self.enrichment_schema = None
        self.contextual_model = None
        self.contextual_mode = None
        self.contextual_batch_size = None
        self.context_max_chars = None
        self.multi_vector_fields = None
        self.default_title_alpha = None
        self.default_field_alphas = None
        self.query_processor_config = None
        self.kb_metadata = {}
        self.source_config = {"website": {"needs_refresh": False}}
        self._initialized = True
        self._last_build_chunk_count: int | None = document_count
        self._source = SimpleNamespace(crawl_errors=[])
        self.vector_db = _FakeVectorDB(document_count)
        self.build_error = build_error
        self.last_force_rebuild: bool | None = None

    def _create_chunking_config(self):
        from framework.knowledge.chunking import ChunkingOverrides, parse_chunking_strategy, resolve_chunking_config

        return resolve_chunking_config(
            self.source_type,
            ChunkingOverrides(
                chunk_size=self.chunk_size,
                overlap=self.overlap_percentage,
                strategy=parse_chunking_strategy(self.chunking_strategy),
            ),
        )

    async def initialize(self, *, load_source: bool = True) -> None:
        self._initialized = True

    async def build_or_load(
        self, *, force_rebuild: bool = False, allow_partial_website_crawl: bool = False
    ) -> set[str]:
        self.last_force_rebuild = force_rebuild
        if self.build_error is not None:
            raise self.build_error
        return {"doc-a", "doc-b"}

    async def save_to_database(self) -> None:
        return None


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
    kb.source_config["website"].update(
        {
            "needs_refresh": True,
            "processing_status": "processing",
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

    with pytest.raises(HTTPException) as exc_info:
        refresh_endpoint._strict_job_uuid(
            {"id": "00000000-0000-0000-0000-000000000001"}, kind=refresh_endpoint._REFRESH_KIND
        )

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == {
        "code": "refresh_invalid_state",
        "message": "Refresh job has an invalid job ID",
    }


@pytest.mark.asyncio
async def test_refresh_job_transitions_queued_processing_completed(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = _FakeWebsiteKB()
    kb.vector_db.cache_fingerprint = refresh.build_kb_cache_fingerprint(kb)
    persisted: list[dict[str, object]] = []

    async def persist_status(_kb: object, **kwargs: object) -> None:
        persisted.append(kwargs)

    monkeypatch.setattr(refresh, "set_current_tenant", lambda _tenant: None)
    set_tenant_context = Mock()
    monkeypatch.setattr(refresh, "set_tenant_context", set_tenant_context)
    monkeypatch.setattr(refresh.KnowledgeBase, "load_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(refresh, "_persist_website_status", persist_status)
    save_results = AsyncMock()
    mark_completed = AsyncMock()
    monkeypatch.setattr(refresh, "save_results", save_results)
    monkeypatch.setattr(refresh, "mark_completed", mark_completed)

    await refresh.process_kb_refresh_job(
        ownership=make_batch_job_ownership("job-1"),
        request_payload={"kb_id": kb.id},
        tenant_id="tenant-a",
    )

    set_tenant_context.assert_called_once_with("tenant-a")

    assert kb.last_force_rebuild is True
    assert [entry["status"] for entry in persisted] == ["processing", "processing", "completed"]
    save_results.assert_awaited_once_with(
        make_batch_job_ownership("job-1"),
        [
            {
                "index": 0,
                "success": True,
                "result": {"documents_indexed": 2, "chunks_indexed": 2},
                "error": None,
            }
        ],
    )
    mark_completed.assert_awaited_once_with(make_batch_job_ownership("job-1"))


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
async def test_legacy_job_payload_with_force_key_still_refreshes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Queued rows written before the internal force flag was removed must keep working."""
    kb = _FakeWebsiteKB()
    kb.vector_db.cache_fingerprint = refresh.build_kb_cache_fingerprint(kb)
    persisted: list[dict[str, object]] = []

    async def persist_status(_kb: object, **kwargs: object) -> None:
        persisted.append(kwargs)

    monkeypatch.setattr(refresh, "set_current_tenant", lambda _tenant: None)
    monkeypatch.setattr(refresh.KnowledgeBase, "load_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(refresh, "_persist_website_status", persist_status)
    monkeypatch.setattr(refresh, "save_results", AsyncMock())
    mark_completed = AsyncMock(return_value=True)
    mark_failed = AsyncMock()
    monkeypatch.setattr(refresh, "mark_completed", mark_completed)
    monkeypatch.setattr(refresh, "mark_failed", mark_failed)

    await refresh.process_kb_refresh_job(
        ownership=make_batch_job_ownership("job-legacy-force"),
        request_payload={"kb_id": kb.id, "force": "true"},
        tenant_id="tenant-a",
    )

    assert kb.last_force_rebuild is True
    assert [entry["status"] for entry in persisted] == ["processing", "processing", "completed"]
    mark_completed.assert_awaited_once_with(make_batch_job_ownership("job-legacy-force"))
    mark_failed.assert_not_awaited()


@pytest.mark.asyncio
async def test_post_publish_finalization_failure_leaves_marker_for_reload_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb = _FakeWebsiteKB()
    kb.vector_db.cache_fingerprint = refresh.build_kb_cache_fingerprint(kb)
    monkeypatch.setattr(refresh, "set_current_tenant", lambda _tenant: None)
    monkeypatch.setattr(refresh.KnowledgeBase, "load_from_database", AsyncMock(return_value=kb))
    save_results = AsyncMock(side_effect=RuntimeError("database unavailable"))
    mark_completed = AsyncMock()
    mark_failed = AsyncMock()
    monkeypatch.setattr(refresh, "save_results", save_results)
    monkeypatch.setattr(refresh, "mark_completed", mark_completed)
    monkeypatch.setattr(refresh, "mark_failed", mark_failed)

    await refresh.process_kb_refresh_job(
        ownership=make_batch_job_ownership("job-post-publish"),
        request_payload={"kb_id": kb.id},
        tenant_id="tenant-a",
    )

    website_config = kb.source_config["website"]
    assert website_config["processing_status"] == "completed"
    assert website_config[refresh.REFRESH_FINALIZATION_KEY]["job_id"] == "job-post-publish"
    assert kb.last_force_rebuild is True
    assert mark_completed.await_count == 0
    mark_failed.assert_not_awaited()

    save_results.side_effect = None
    mark_completed.return_value = True

    await refresh.process_kb_refresh_job(
        ownership=make_batch_job_ownership("job-post-publish"),
        request_payload={"kb_id": kb.id},
        tenant_id="tenant-a",
    )

    assert kb.source_config["website"]["processing_status"] == "completed"
    assert refresh.REFRESH_FINALIZATION_KEY not in kb.source_config["website"]
    assert kb.vector_db.document_count_value == 2
    assert kb.build_error is None
    assert save_results.await_count == 2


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
    monkeypatch.setattr(refresh, "_persist_queued_website_status", persist_status)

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
        id=UUID(kb.id),
        request=Request({"type": "http", "headers": []}),
        current_user=current_user,
    )

    assert response.job_id == UUID(job_id)
    assert response.kb_id == UUID(kb.id)
    assert response.status.value == "queued"
    assert response.progress.processed == 0
    assert response.progress.total == 1


@pytest.mark.asyncio
async def test_refresh_status_route_rejects_unauthorized_knowledge_base(monkeypatch: pytest.MonkeyPatch) -> None:
    async def deny(_kb_id: str, _current_user: object, *, request: Request, write: bool) -> None:
        assert request.scope["type"] == "http"
        assert write is False
        raise HTTPException(status_code=403, detail="forbidden")

    monkeypatch.setattr(refresh_endpoint, "get_authorized_kb_from_database", deny)

    with pytest.raises(HTTPException) as exc_info:
        await refresh_endpoint.get_knowledge_base_refresh_status(
            id=uuid4(),
            job_id=uuid4(),
            request=Request({"type": "http", "headers": []}),
            current_user=_auth_user("tenant-a"),
        )

    assert exc_info.value.status_code == 403


def test_status_endpoint_rejects_wrong_tenant_job() -> None:
    kb_id = str(uuid4())
    job = _job(str(uuid4()), tenant_id="tenant-b", kb_id=kb_id)

    with pytest.raises(HTTPException) as exc_info:
        refresh_endpoint._validated_index_job(
            job, kb_id=kb_id, tenant_id="tenant-a", kind=refresh_endpoint._REFRESH_KIND
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == {"code": "refresh_not_found", "message": "Refresh job not found"}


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


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["refresh", "reindex"])
async def test_index_submit_without_funding_creates_no_job(monkeypatch, operation) -> None:
    kb = _FakeWebsiteKB()
    authorize = AsyncMock(return_value=kb)
    submit = AsyncMock()
    monkeypatch.setattr(refresh_endpoint, "get_authorized_kb_from_database", authorize)
    monkeypatch.setattr(refresh_endpoint, f"submit_{operation}_job", submit)
    principal = _auth_user("tenant-a").model_copy(update={"runtime_budget_context": None})
    with pytest.raises(HTTPException) as exc_info:
        await getattr(refresh_endpoint, f"{operation}_knowledge_base")(
            request=Request({"type": "http", "headers": []}), id=UUID(kb.id), current_user=principal
        )
    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == {
        "code": f"{operation}_budget_unavailable",
        "message": f"Budget context is unavailable for knowledge-base {operation}.",
    }
    authorize.assert_awaited_once()
    assert authorize.await_args.kwargs["write"] is True
    submit.assert_not_awaited()
