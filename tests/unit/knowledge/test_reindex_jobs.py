from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from fastapi import HTTPException, Request
import pytest

from app.endpoints.knowledge_bases import refresh as refresh_endpoint
from framework.knowledge import refresh
from framework.knowledge.knowledge_base import KnowledgeBase
from tests.fixtures.batch_jobs import make_batch_job_ownership
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _auth_user(tenant_name: str):
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|reindex-test"),
        email="reindex@example.com",
        tenant_name=tenant_name,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["refresh", "reindex"])
async def test_index_submission_without_funding_does_not_queue(monkeypatch, operation) -> None:
    kb = SimpleNamespace(id=str(uuid4()))
    submit = AsyncMock()
    monkeypatch.setattr(refresh_endpoint, "get_authorized_kb_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(refresh_endpoint, f"submit_{operation}_job", submit)
    principal = _auth_user("tenant-a").model_copy(update={"runtime_budget_context": None})
    endpoint = getattr(refresh_endpoint, f"{operation}_knowledge_base")
    with pytest.raises(HTTPException) as exc:
        await endpoint(
            knowledge_base_id=UUID(kb.id), request=Request({"type": "http", "headers": []}), current_user=principal
        )
    assert exc.value.status_code == 503
    assert exc.value.detail["code"] == f"{operation}_budget_unavailable"
    submit.assert_not_awaited()


def _file_kb():
    return SimpleNamespace(id=str(uuid4()), source_type="file", source_paths=[])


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


@pytest.mark.asyncio
async def test_reindex_job_cannot_change_another_knowledge_bases_status(monkeypatch):
    ownership = make_batch_job_ownership(str(uuid4()))
    job = _job(ownership.job_id, kb_id=str(uuid4()), status="processing")
    monkeypatch.setattr(refresh, "get_status", AsyncMock(return_value=job))
    failed = AsyncMock(return_value=True)
    monkeypatch.setattr(refresh, "mark_failed", failed)
    write_status = AsyncMock()
    monkeypatch.setattr(refresh, "_write_owned_reindex_status", write_status)

    await refresh.process_kb_reindex_job(
        ownership=ownership, request_payload={"kb_id": str(uuid4())}, tenant_id="tenant-a"
    )

    write_status.assert_not_awaited()
    failed.assert_awaited_once_with(
        ownership, "Knowledge-base reindex failed: Reindex job does not own this knowledge base"
    )


@pytest.mark.asyncio
async def test_reindex_failure_terminalizes_job_when_status_persistence_also_fails(monkeypatch):
    kb = KnowledgeBase(name="Reindex failure", description="", tenant="tenant-a")
    ownership = make_batch_job_ownership(str(uuid4()))
    job = _job(ownership.job_id, kb_id=kb.id, status="processing")
    job["metadata"]["config"]["source_versions"] = [{"document_id": "source.txt", "generation": str(uuid4())}]
    monkeypatch.setattr(refresh, "get_status", AsyncMock(return_value=job))
    monkeypatch.setattr(refresh.KnowledgeBase, "load_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(kb, "_prepare_embedding_model", AsyncMock())
    monkeypatch.setattr(
        refresh, "begin_source_processing", AsyncMock(side_effect=ValueError("Original is unavailable"))
    )
    failed = AsyncMock(return_value=True)
    monkeypatch.setattr(refresh, "mark_failed", failed)

    async def write_status(_ownership, _kb_id, status):
        if status == "failed":
            raise ConnectionError("Status write unavailable")

    monkeypatch.setattr(refresh, "_write_owned_reindex_status", write_status)

    await refresh.process_kb_reindex_job(ownership=ownership, request_payload={"kb_id": kb.id}, tenant_id="tenant-a")

    failed.assert_awaited_once_with(ownership, "Knowledge-base reindex failed: Original is unavailable")


@pytest.mark.asyncio
async def test_reindex_submit_route_returns_accepted_durable_job(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = _file_kb()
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
        knowledge_base_id=UUID(kb.id),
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
    kb = _file_kb()
    kb.source_type = "website"
    monkeypatch.setattr(refresh_endpoint, "get_authorized_kb_from_database", AsyncMock(return_value=kb))

    with pytest.raises(HTTPException) as exc_info:
        await refresh_endpoint.reindex_knowledge_base(
            knowledge_base_id=UUID(kb.id),
            request=Request({"type": "http", "headers": []}),
            current_user=_auth_user("tenant-a"),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail["code"] == "reindex_not_supported"
    assert "refresh" in exc_info.value.detail["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", [refresh.IndexJobConflictError, refresh.SourceGenerationConflict])
async def test_reindex_submit_route_maps_conflict_to_409(monkeypatch: pytest.MonkeyPatch, conflict) -> None:
    kb = _file_kb()
    monkeypatch.setattr(refresh_endpoint, "get_authorized_kb_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(
        refresh_endpoint,
        "submit_reindex_job",
        AsyncMock(side_effect=conflict("An active 'kb_refresh' job already owns this index")),
    )

    with pytest.raises(HTTPException) as exc_info:
        await refresh_endpoint.reindex_knowledge_base(
            knowledge_base_id=UUID(kb.id),
            request=Request({"type": "http", "headers": []}),
            current_user=_auth_user("tenant-a"),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "reindex_conflict"


@pytest.mark.asyncio
async def test_reindex_submit_route_preserves_authorization_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def deny(_kb_id: str, _current_user: object, *, request: Request, write: bool, management: bool) -> None:
        assert request.scope["type"] == "http"
        assert write is True
        assert management is True
        raise HTTPException(status_code=403, detail="forbidden")

    monkeypatch.setattr(refresh_endpoint, "get_authorized_kb_from_database", deny)

    with pytest.raises(HTTPException) as exc_info:
        await refresh_endpoint.reindex_knowledge_base(
            knowledge_base_id=uuid4(),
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
            knowledge_base_id=UUID(kb_id),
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
