from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

from fastapi import HTTPException, Request
import pytest

from app.endpoints.knowledge_bases import refresh as refresh_endpoint, router
from framework.budget import tenant_budget_context
from framework.knowledge import refresh
from tests.fixtures.batch_jobs import make_batch_job_ownership
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _auth_user(tenant_name: str):
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|reindex-test"),
        email="reindex@example.com",
        tenant_name=tenant_name,
    )


class _FakeFileKB:
    """File-based KB double exposing exactly the reindex worker's contract."""

    def __init__(
        self,
        *,
        fail_on_key: str | None = None,
        empty_on_key: str | None = None,
        stale_document_ids: list[str] | None = None,
        existing_source_files_by_s3_key: dict[str, str] | None = None,
    ) -> None:
        self.id = str(uuid4())
        self.source_type = "file"
        self.source_paths: list[str] = []
        self.source_config: dict[str, object] | None = {"needs_reindex": True}
        self.fail_on_key = fail_on_key
        self.empty_on_key = empty_on_key
        self.processed: list[tuple[str, bool]] = []
        self.source_file_arguments: list[str | None] = []
        self.saved = 0
        self._initialized = False
        self.updated_at = datetime(2026, 8, 16, tzinfo=timezone.utc)
        self.stale_document_ids = list(stale_document_ids or [])
        self.existing_source_files_by_s3_key = dict(existing_source_files_by_s3_key or {})
        self.deleted_document_ids: list[str] = []
        self.vector_db = SimpleNamespace(
            list_documents=self._list_documents,
            delete_document_chunks=self._delete_document_chunks,
        )

    async def _list_documents(self) -> list[dict[str, object]]:
        reindexed = [{"document_id": key} for key, _force in self.processed if key != self.fail_on_key]
        previous_sources = [
            {"document_id": f"legacy:{s3_key}", "s3_key": s3_key, "source_file": source_file}
            for s3_key, source_file in self.existing_source_files_by_s3_key.items()
        ]
        return reindexed + previous_sources + [{"document_id": document_id} for document_id in self.stale_document_ids]

    async def _delete_document_chunks(self, document_id: str) -> int:
        self.deleted_document_ids.append(document_id)
        return 1

    async def initialize(self, *, load_source: bool = True) -> None:
        self._initialized = True

    async def process_file_incrementally(
        self,
        s3_key: str,
        force_reprocess: bool = False,
        source_file: str | None = None,
    ) -> dict[str, object]:
        self.processed.append((s3_key, force_reprocess))
        self.source_file_arguments.append(source_file)
        if s3_key == self.fail_on_key:
            return {"status": "error", "message": "extraction failed"}
        if s3_key == self.empty_on_key:
            return {
                "status": "skipped_empty",
                "message": "No chunks extracted from file",
                "document_id": s3_key,
                "file_hash": "hash",
                "chunk_count": 0,
                "s3_key": s3_key,
            }
        return {
            "status": "updated",
            "document_id": s3_key,
            "file_hash": "hash",
            "chunk_count": 3,
            "s3_key": s3_key,
        }

    async def save_to_database(self) -> None:
        self.saved += 1


def _fake_s3(files: list[dict[str, str]]):
    return SimpleNamespace(list_kb_files=AsyncMock(return_value=files))


def _job(job_id: str, *, tenant_id: str = "tenant-a", kb_id: str | None = None, status: str = "queued") -> dict:
    return {
        "id": job_id,
        "status": status,
        "processed_items": 0,
        "total_items": 1,
        "metadata": {
            "operation": refresh.KB_REINDEX_OPERATION,
            "tenant_id": tenant_id,
            "config": {"kb_id": kb_id or str(uuid4())},
        },
    }


class _RecordingSession:
    """Session double recording every (statement, params) pair it executes."""

    def __init__(self, row: SimpleNamespace | None = None) -> None:
        self.row = row
        self.executed: list[tuple[str, dict[str, object]]] = []

    async def execute(self, statement: object, params: dict[str, object]) -> object:
        self.executed.append((str(statement), dict(params)))
        row = self.row

        class _Result:
            def first(self) -> SimpleNamespace | None:
                return row

        return _Result()

    async def commit(self) -> None:
        return None

    async def __aenter__(self) -> _RecordingSession:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


def _patch_session(monkeypatch: pytest.MonkeyPatch, session: _RecordingSession) -> None:
    monkeypatch.setattr(
        refresh, "get_database", AsyncMock(return_value=SimpleNamespace(async_session_factory=lambda: session))
    )


def test_reindex_routes_are_registered() -> None:
    routes = {(method, route.path) for route in router.routes for method in route.methods}
    assert ("POST", "/knowledge-bases/{id}/reindex") in routes
    assert ("GET", "/knowledge-bases/{id}/reindex/{job_id}") in routes


@pytest.mark.asyncio
async def test_reindex_worker_reprocesses_every_file_and_clears_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = _FakeFileKB(
        existing_source_files_by_s3_key={
            "knowledge_bases/kb/a.pdf": "/tmp/a.pdf",
            "knowledge_bases/kb/b.md": "/tmp/b.md",
        }
    )
    session = _RecordingSession()
    _patch_session(monkeypatch, session)
    monkeypatch.setattr(refresh, "set_current_tenant", lambda _tenant: None)
    set_tenant_context = Mock()
    monkeypatch.setattr(refresh, "set_tenant_context", set_tenant_context)
    monkeypatch.setattr(refresh.KnowledgeBase, "load_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(
        "framework.services.s3_service.get_s3_service",
        lambda _tenant: _fake_s3([{"key": "knowledge_bases/kb/a.pdf"}, {"key": "knowledge_bases/kb/b.md"}]),
    )
    save_results = AsyncMock()
    mark_completed = AsyncMock(return_value=True)
    mark_failed = AsyncMock()
    monkeypatch.setattr(refresh, "save_results", save_results)
    monkeypatch.setattr(refresh, "mark_completed", mark_completed)
    monkeypatch.setattr(refresh, "mark_failed", mark_failed)

    await refresh.process_kb_reindex_job(
        ownership=make_batch_job_ownership("job-reindex-1"),
        request_payload={"kb_id": kb.id},
        tenant_id="tenant-a",
    )

    set_tenant_context.assert_called_once_with("tenant-a")

    assert kb.processed == [
        ("knowledge_bases/kb/a.pdf", True),
        ("knowledge_bases/kb/b.md", True),
    ]
    assert kb.source_file_arguments == ["/tmp/a.pdf", "/tmp/b.md"]
    # The flag clear must be a targeted jsonb key removal, never a full-row
    # save from the worker's stale KB snapshot (which would clobber
    # concurrent admin edits).
    assert kb.saved == 0
    (clear_sql, clear_params) = session.executed[-1]
    assert "#- '{source_config,needs_reindex}'" in clear_sql
    assert "updated_at = :expected_updated_at" in clear_sql
    assert clear_params == {"kb_id": kb.id, "expected_updated_at": kb.updated_at}
    save_results.assert_awaited_once_with(
        make_batch_job_ownership("job-reindex-1"),
        [
            {
                "index": 0,
                "success": True,
                "result": {"documents_indexed": 2, "chunks_indexed": 6},
                "error": None,
            }
        ],
    )
    mark_completed.assert_awaited_once_with(make_batch_job_ownership("job-reindex-1"))
    mark_failed.assert_not_awaited()


@pytest.mark.asyncio
async def test_reindex_worker_prunes_documents_not_backed_by_stored_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stale identity families (e.g. local staging-path document ids) must not survive a reindex.

    The synchronous create path indexes documents under a local-path identity while
    the durable reindex indexes the same stored files under their S3-key identity;
    without pruning, the corpus doubles and every search returns each chunk twice.
    """
    kb = _FakeFileKB(stale_document_ids=["local-path-identity-a", "local-path-identity-b"])
    session = _RecordingSession()
    _patch_session(monkeypatch, session)
    monkeypatch.setattr(refresh, "set_current_tenant", lambda _tenant: None)
    monkeypatch.setattr(refresh.KnowledgeBase, "load_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(
        "framework.services.s3_service.get_s3_service",
        lambda _tenant: _fake_s3([{"key": "knowledge_bases/kb/a.pdf"}]),
    )
    monkeypatch.setattr(refresh, "save_results", AsyncMock())
    monkeypatch.setattr(refresh, "mark_completed", AsyncMock(return_value=True))
    monkeypatch.setattr(refresh, "mark_failed", AsyncMock())

    await refresh.process_kb_reindex_job(
        ownership=make_batch_job_ownership("job-reindex-prune"),
        request_payload={"kb_id": kb.id},
        tenant_id="tenant-a",
    )

    assert kb.processed == [("knowledge_bases/kb/a.pdf", True)]
    assert sorted(kb.deleted_document_ids) == ["local-path-identity-a", "local-path-identity-b"]


@pytest.mark.asyncio
async def test_reindex_worker_per_file_failure_names_file_and_keeps_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = _FakeFileKB(fail_on_key="knowledge_bases/kb/b.md")
    session = _RecordingSession()
    _patch_session(monkeypatch, session)
    monkeypatch.setattr(refresh, "set_current_tenant", lambda _tenant: None)
    monkeypatch.setattr(refresh.KnowledgeBase, "load_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(
        "framework.services.s3_service.get_s3_service",
        lambda _tenant: _fake_s3([{"key": "knowledge_bases/kb/a.pdf"}, {"key": "knowledge_bases/kb/b.md"}]),
    )
    failed: list[str] = []

    async def mark_failed(ownership: object, error: str) -> bool:
        failed.append(error)
        return True

    mark_completed = AsyncMock()
    monkeypatch.setattr(refresh, "mark_failed", mark_failed)
    monkeypatch.setattr(refresh, "mark_completed", mark_completed)

    await refresh.process_kb_reindex_job(
        ownership=make_batch_job_ownership("job-reindex-2"),
        request_payload={"kb_id": kb.id},
        tenant_id="tenant-a",
    )

    # The first document was already replaced with current settings before the
    # failure; the job terminalizes naming the failing file and the flag stays
    # set so a retry converges the remaining documents.
    assert kb.processed[0] == ("knowledge_bases/kb/a.pdf", True)
    assert len(failed) == 1
    assert "knowledge_bases/kb/b.md" in failed[0]
    assert "extraction failed" in failed[0]
    assert session.executed == []  # needs_reindex is never cleared on failure
    assert kb.saved == 0
    mark_completed.assert_not_awaited()


@pytest.mark.asyncio
async def test_reindex_worker_tolerates_zero_chunk_file_and_clears_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stored file with zero extractable chunks must not brick the reindex.

    ``POST /documents`` uploads to S3 before processing, so an image-only PDF
    can live among the stored sources with no indexed chunks. That is a
    permanent property of the file — if the worker treats it as a failure,
    every retry dies at the same file and ``needs_reindex`` never clears,
    contradicting the per-file convergence contract. The skip is counted, the
    file's stale chunks from any previous non-empty version are pruned, and
    the job completes.
    """
    kb = _FakeFileKB(empty_on_key="knowledge_bases/kb/scan.pdf")
    session = _RecordingSession()
    _patch_session(monkeypatch, session)
    monkeypatch.setattr(refresh, "set_current_tenant", lambda _tenant: None)
    monkeypatch.setattr(refresh.KnowledgeBase, "load_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(
        "framework.services.s3_service.get_s3_service",
        lambda _tenant: _fake_s3([{"key": "knowledge_bases/kb/a.pdf"}, {"key": "knowledge_bases/kb/scan.pdf"}]),
    )
    save_results = AsyncMock()
    mark_completed = AsyncMock(return_value=True)
    mark_failed = AsyncMock()
    monkeypatch.setattr(refresh, "save_results", save_results)
    monkeypatch.setattr(refresh, "mark_completed", mark_completed)
    monkeypatch.setattr(refresh, "mark_failed", mark_failed)

    await refresh.process_kb_reindex_job(
        ownership=make_batch_job_ownership("job-reindex-empty"),
        request_payload={"kb_id": kb.id},
        tenant_id="tenant-a",
    )

    assert kb.processed == [
        ("knowledge_bases/kb/a.pdf", True),
        ("knowledge_bases/kb/scan.pdf", True),
    ]
    # The empty file indexes nothing now, so chunks a previous non-empty
    # version left behind are stale and must be pruned.
    assert kb.deleted_document_ids == ["knowledge_bases/kb/scan.pdf"]
    (clear_sql, clear_params) = session.executed[-1]
    assert "#- '{source_config,needs_reindex}'" in clear_sql
    assert "updated_at = :expected_updated_at" in clear_sql
    assert clear_params == {"kb_id": kb.id, "expected_updated_at": kb.updated_at}
    save_results.assert_awaited_once_with(
        make_batch_job_ownership("job-reindex-empty"),
        [
            {
                "index": 0,
                "success": True,
                "result": {"documents_indexed": 1, "chunks_indexed": 3},
                "error": None,
            }
        ],
    )
    mark_completed.assert_awaited_once_with(make_batch_job_ownership("job-reindex-empty"))
    mark_failed.assert_not_awaited()


@pytest.mark.asyncio
async def test_reindex_worker_rejects_website_kb(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = _FakeFileKB()
    kb.source_type = "website"
    monkeypatch.setattr(refresh, "set_current_tenant", lambda _tenant: None)
    monkeypatch.setattr(refresh.KnowledgeBase, "load_from_database", AsyncMock(return_value=kb))
    failed: list[str] = []

    async def mark_failed(ownership: object, error: str) -> bool:
        failed.append(error)
        return True

    monkeypatch.setattr(refresh, "mark_failed", mark_failed)

    await refresh.process_kb_reindex_job(
        ownership=make_batch_job_ownership("job-reindex-3"),
        request_payload={"kb_id": kb.id},
        tenant_id="tenant-a",
    )

    assert failed and "file-based knowledge bases only" in failed[0]
    assert kb.processed == []


@pytest.mark.asyncio
async def test_duplicate_reindex_submit_returns_active_durable_job(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _RecordingSession(SimpleNamespace(id="existing-job", status="processing", operation="kb_reindex"))
    _patch_session(monkeypatch, session)
    create_job = AsyncMock()
    monkeypatch.setattr(refresh, "create_job_in_session", create_job)
    kb = _FakeFileKB()

    submission = await refresh.submit_reindex_job(
        kb=kb, user_id="user-a", tenant_id="tenant-a", budget_context=tenant_budget_context("tenant-a")
    )

    assert submission.job_id == "existing-job"
    assert submission.status == "processing"
    create_job.assert_not_awaited()
    assert len(session.executed) == 2  # advisory lock + active-job dedup query


@pytest.mark.asyncio
async def test_reindex_submit_conflicts_with_active_refresh_job(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _RecordingSession(SimpleNamespace(id="refresh-job", status="processing", operation="kb_refresh"))
    _patch_session(monkeypatch, session)
    create_job = AsyncMock()
    monkeypatch.setattr(refresh, "create_job_in_session", create_job)
    kb = _FakeFileKB()

    with pytest.raises(refresh.IndexJobConflictError, match="kb_refresh"):
        await refresh.submit_reindex_job(
            kb=kb, user_id="user-a", tenant_id="tenant-a", budget_context=tenant_budget_context("tenant-a")
        )

    create_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_reindex_resubmit_after_terminal_job_creates_new_job_without_durable_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A completed job must not block later reindexes of the same KB.

    The batch-store unique idempotency-key index covers terminal jobs too, so a
    durable per-KB key would 500 every resubmission after the first success.
    Serialization comes from the advisory lock + the active-job query instead,
    which dedupes on operation + config kb_id, not on an idempotency key.
    """
    session = _RecordingSession(row=None)  # no ACTIVE job; a terminal one may exist in the store
    _patch_session(monkeypatch, session)
    create_job = AsyncMock(return_value=None)
    monkeypatch.setattr(refresh, "create_job_in_session", create_job)
    kb = _FakeFileKB()

    submission = await refresh.submit_reindex_job(
        kb=kb, user_id="user-a", tenant_id="tenant-a", budget_context=tenant_budget_context("tenant-a")
    )

    assert submission.status == "queued"
    create_job.assert_awaited_once()
    metadata = create_job.await_args.kwargs["metadata"]
    assert metadata.idempotency_key is None
    assert metadata.budget_context == tenant_budget_context("tenant-a").model_dump(mode="json", by_alias=True)
    dedupe_sql, dedupe_params = session.executed[-1]
    assert "config'->>'kb_id'" in dedupe_sql
    assert "'queued', 'processing'" in dedupe_sql
    assert dedupe_params["kb_id"] == kb.id


@pytest.mark.asyncio
async def test_reindex_submit_route_returns_accepted_durable_job(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = _FakeFileKB()
    job_id = str(uuid4())
    monkeypatch.setattr(refresh_endpoint, "get_authorized_kb_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(
        refresh_endpoint,
        "submit_reindex_job",
        AsyncMock(return_value=refresh.RefreshJobSubmission(job_id=job_id, status="queued")),
    )
    monkeypatch.setattr(
        refresh_endpoint,
        "get_status",
        AsyncMock(return_value=_job(job_id, tenant_id="tenant-a", kb_id=kb.id)),
    )

    response = await refresh_endpoint.reindex_knowledge_base(
        id=UUID(kb.id),
        request=Request({"type": "http", "headers": []}),
        current_user=_auth_user("tenant-a"),
    )

    assert response.job_id == UUID(job_id)
    assert response.kb_id == UUID(kb.id)
    assert response.status.value == "queued"
    assert response.progress.processed == 0
    assert response.progress.total == 1


@pytest.mark.asyncio
async def test_reindex_submit_route_rejects_website_kb_pointing_at_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kb = _FakeFileKB()
    kb.source_type = "website"
    monkeypatch.setattr(refresh_endpoint, "get_authorized_kb_from_database", AsyncMock(return_value=kb))

    with pytest.raises(HTTPException) as exc_info:
        await refresh_endpoint.reindex_knowledge_base(
            id=UUID(kb.id),
            request=Request({"type": "http", "headers": []}),
            current_user=_auth_user("tenant-a"),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail["code"] == "reindex_not_supported"
    assert "refresh" in exc_info.value.detail["message"]


@pytest.mark.asyncio
async def test_reindex_submit_route_maps_conflict_to_409(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = _FakeFileKB()
    monkeypatch.setattr(refresh_endpoint, "get_authorized_kb_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(
        refresh_endpoint,
        "submit_reindex_job",
        AsyncMock(side_effect=refresh.IndexJobConflictError("An active 'kb_refresh' job already owns this index")),
    )

    with pytest.raises(HTTPException) as exc_info:
        await refresh_endpoint.reindex_knowledge_base(
            id=UUID(kb.id),
            request=Request({"type": "http", "headers": []}),
            current_user=_auth_user("tenant-a"),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "reindex_conflict"


@pytest.mark.asyncio
async def test_reindex_submit_route_preserves_authorization_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def deny(_kb_id: str, _current_user: object, *, request: Request, write: bool) -> None:
        assert request.scope["type"] == "http"
        assert write is True
        raise HTTPException(status_code=403, detail="forbidden")

    monkeypatch.setattr(refresh_endpoint, "get_authorized_kb_from_database", deny)

    with pytest.raises(HTTPException) as exc_info:
        await refresh_endpoint.reindex_knowledge_base(
            id=uuid4(),
            request=Request({"type": "http", "headers": []}),
            current_user=_auth_user("tenant-a"),
        )

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_reindex_status_route_rejects_refresh_job_id(monkeypatch: pytest.MonkeyPatch) -> None:
    kb_id = str(uuid4())
    job = _job(str(uuid4()), kb_id=kb_id)
    job["metadata"]["operation"] = refresh.KB_REFRESH_OPERATION
    monkeypatch.setattr(refresh_endpoint, "get_authorized_kb_from_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(refresh_endpoint, "get_status", AsyncMock(return_value=job))

    with pytest.raises(HTTPException) as exc_info:
        await refresh_endpoint.get_knowledge_base_reindex_status(
            id=UUID(kb_id),
            job_id=uuid4(),
            request=Request({"type": "http", "headers": []}),
            current_user=_auth_user("tenant-a"),
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == {"code": "reindex_not_found", "message": "Reindex job not found"}


@pytest.mark.asyncio
async def test_reindex_failed_status_uses_reindex_error_code() -> None:
    job_id = str(uuid4())
    kb_id = str(uuid4())
    job = _job(job_id, kb_id=kb_id, status="failed")
    job["error"] = "Reindex failed for file 'knowledge_bases/kb/a.pdf': extraction failed"

    response = await refresh_endpoint._index_job_response(job, kb_id=kb_id, kind=refresh_endpoint._REINDEX_KIND)

    assert response.status.value == "failed"
    assert response.error is not None
    assert response.error.code == "reindex_failed"
    assert "knowledge_bases/kb/a.pdf" in response.error.message
