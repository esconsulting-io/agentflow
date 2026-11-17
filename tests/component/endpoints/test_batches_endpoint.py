"""Focused ownership tests for batch endpoints."""

from __future__ import annotations

from datetime import UTC, datetime
from io import BytesIO
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException, UploadFile
import pytest

from app.endpoints import batches
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.batch.models import CompletionRequest, OperationJobResponse
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.core, pytest.mark.unit]


def _user(user_id: str = canonical_test_user_id("auth0|owner")) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=user_id,
        email="owner@example.com",
        tenant_name="tenant-a",
        name="Owner",
    )


def _job(owner_id: str | None = canonical_test_user_id("auth0|owner")) -> dict:
    return {
        "id": "batch-1",
        "status": "completed",
        "processed_items": 1,
        "total_items": 1,
        "created_by_user_id": owner_id,
        "created_at": datetime(2026, 4, 25, tzinfo=UTC),
        "started_at": None,
        "completed_at": None,
        "error": None,
        "metadata": {"tenant_id": "tenant-a"},
    }


def _job_with_tenant(tenant_id: str, owner_id: str | None = canonical_test_user_id("auth0|owner")) -> dict:
    job = _job(owner_id)
    job["metadata"] = {"tenant_id": tenant_id}
    return job


@pytest.mark.asyncio
async def test_get_batch_status_hides_non_owner_job():
    with (
        patch.object(
            batches, "get_status", new=AsyncMock(return_value=_job(canonical_test_user_id("auth0|someone_else")))
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        await batches.get_batch_status("batch-1", current_user=_user())

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Job not found"


@pytest.mark.asyncio
async def test_get_batch_status_hides_missing_owner_job():
    with (
        patch.object(batches, "get_status", new=AsyncMock(return_value=_job(None))),
        pytest.raises(HTTPException) as exc_info,
    ):
        await batches.get_batch_status("batch-1", current_user=_user())

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Job not found"


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata", [None, {"operation": "metadata-without-tenant"}])
async def test_get_batch_status_allows_owner_job_without_tenant_metadata(metadata):
    job = _job(canonical_test_user_id("auth0|owner"))
    job["metadata"] = metadata
    with patch.object(batches, "get_status", new=AsyncMock(return_value=job)):
        response = await batches.get_batch_status("batch-1", current_user=_user())

    assert response.id == "batch-1"
    assert response.created_by_user_id == canonical_test_user_id("auth0|owner")


@pytest.mark.asyncio
async def test_get_batch_status_hides_same_user_job_from_other_tenant():
    with (
        patch.object(batches, "get_status", new=AsyncMock(return_value=_job_with_tenant("tenant-b"))),
        pytest.raises(HTTPException) as exc_info,
    ):
        await batches.get_batch_status("batch-1", current_user=_user())

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Job not found"


@pytest.mark.asyncio
async def test_get_batch_output_hides_non_owner_and_does_not_read_results():
    get_results = AsyncMock(return_value=[{"ok": True}])
    with (
        patch.object(
            batches, "get_status", new=AsyncMock(return_value=_job(canonical_test_user_id("auth0|someone_else")))
        ),
        patch.object(batches, "get_results", new=get_results),
        pytest.raises(HTTPException) as exc_info,
    ):
        await batches.get_batch_output("batch-1", current_user=_user())

    assert exc_info.value.status_code == 404
    get_results.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_batch_status_allows_owner():
    with patch.object(batches, "get_status", new=AsyncMock(return_value=_job(canonical_test_user_id("auth0|owner")))):
        response = await batches.get_batch_status("batch-1", current_user=_user())

    assert response.id == "batch-1"
    assert response.created_by_user_id == canonical_test_user_id("auth0|owner")


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["owner", "other-user", "other-tenant"])
async def test_kb_upload_status_exposes_extraction_outcomes_only_to_owner(owner):
    job = _job(canonical_test_user_id(f"auth0|{'owner' if owner == 'other-tenant' else owner}"))
    job.update(total_items=3, processed_items=3)
    if owner == "other-tenant":
        job["metadata"]["tenant_id"] = "tenant-b"
    job["metadata"]["operation"] = "kb_ingest"
    count_items = AsyncMock(return_value={"indexed_items": 1, "empty_items": 1, "failed_items": 1})
    with (
        patch.object(batches, "get_status", new=AsyncMock(return_value=job)),
        patch.object(batches, "count_kb_ingest_outcomes", new=count_items),
    ):
        if owner != "owner":
            with pytest.raises(HTTPException) as exc:
                await batches.get_batch_status("batch-1", current_user=_user())
            assert exc.value.status_code == 404
            count_items.assert_not_awaited()
        else:
            response = await batches.get_batch_status("batch-1", current_user=_user())
            assert response.status == "completed"
            assert response.failed_items == 1
            assert response.empty_items == 1
            assert response.indexed_items == 1
            count_items.assert_awaited_once_with("batch-1")


@pytest.mark.asyncio
async def test_get_batch_status_reconciles_completed_kb_refresh_marker():
    job = _job(canonical_test_user_id("auth0|owner"))
    job["metadata"] = {
        "operation": "kb_refresh",
        "tenant_id": "tenant-a",
        "config": {"kb_id": "kb-1", "force": False},
    }
    refreshed = dict(job)
    refreshed["metadata"] = job["metadata"]
    get_status = AsyncMock(side_effect=[job, refreshed])
    reconcile = AsyncMock(return_value=True)
    kb = object()
    with (
        patch.object(batches, "get_status", new=get_status),
        patch.object(batches, "set_current_tenant") as set_current_tenant,
        patch.object(batches.KnowledgeBase, "load_from_database", new=AsyncMock(return_value=kb)),
        patch.object(batches, "reconcile_refresh_finalization", new=reconcile),
    ):
        response = await batches.get_batch_status("batch-1", current_user=_user())

    reconcile.assert_awaited_once_with(kb, job_id="batch-1", job_status="completed")
    set_current_tenant.assert_called_once_with("tenant-a")
    assert response.id == "batch-1"
    assert get_status.await_count == 2


@pytest.mark.asyncio
async def test_stream_batch_status_emits_initial_and_terminal_statuses():
    processing = _job(canonical_test_user_id("auth0|owner"))
    processing["status"] = "processing"
    processing["started_at"] = datetime(2026, 4, 25, 0, 1, tzinfo=UTC)
    completed = _job(canonical_test_user_id("auth0|owner"))
    completed["status"] = "completed"
    completed["completed_at"] = datetime(2026, 4, 25, 0, 2, tzinfo=UTC)
    get_status = AsyncMock(side_effect=[processing, processing, completed])
    lease = Mock()
    acquire_slot = AsyncMock(return_value=lease)

    def _create_sse_response(event_generator, **kwargs):
        assert kwargs["cancel_on_disconnect"] is False
        assert kwargs["sse_lease"] is lease
        return event_generator

    with (
        patch.object(batches, "get_status", new=get_status),
        patch("framework.streaming.capacity.try_acquire_sse_slot", new=acquire_slot),
        patch.object(batches, "create_sse_response", new=_create_sse_response),
    ):
        stream = await batches.stream_batch_status("batch-1", poll_interval=0.001, current_user=_user())
        events = [event async for event in stream]

    acquire_slot.assert_awaited_once_with(tenant_id="tenant-a", user_id=canonical_test_user_id("auth0|owner"))
    assert [event["status"] for event in events] == ["processing", "completed"]
    assert events[0]["type"] == "batch.status"
    assert events[0]["job"]["progress"] == {"processed": 1, "total": 1, "percent": 100.0}


@pytest.mark.asyncio
async def test_stream_batch_status_stops_for_submission_unknown_recovery_state():
    submission_unknown = _job(canonical_test_user_id("auth0|owner"))
    submission_unknown["status"] = "submission_unknown"
    submission_unknown["completed_at"] = None
    submission_unknown["error"] = "Provider submission outcome is unknown"

    with patch.object(batches, "get_status", new=AsyncMock(return_value=submission_unknown)) as get_status:
        events = [
            event
            async for event in batches._batch_status_events(
                "batch-1",
                current_user=_user(),
                poll_interval=0,
            )
        ]

    assert [event["status"] for event in events] == ["submission_unknown"]
    assert events[0]["job"]["error"] == "Provider submission outcome is unknown"
    get_status.assert_awaited_once_with("batch-1")


@pytest.mark.asyncio
async def test_stream_batch_status_hides_non_owner_before_acquiring_sse_slot():
    acquire_slot = AsyncMock(return_value=True)
    with (
        patch.object(
            batches, "get_status", new=AsyncMock(return_value=_job(canonical_test_user_id("auth0|someone_else")))
        ),
        patch("framework.streaming.capacity.try_acquire_sse_slot", new=acquire_slot),
        pytest.raises(HTTPException) as exc_info,
    ):
        await batches.stream_batch_status("batch-1", current_user=_user())

    assert exc_info.value.status_code == 404
    acquire_slot.assert_not_awaited()


@pytest.mark.asyncio
async def test_stream_batch_status_hides_other_tenant_before_acquiring_sse_slot():
    acquire_slot = AsyncMock(return_value=True)
    with (
        patch.object(batches, "get_status", new=AsyncMock(return_value=_job_with_tenant("tenant-b"))),
        patch("framework.streaming.capacity.try_acquire_sse_slot", new=acquire_slot),
        pytest.raises(HTTPException) as exc_info,
    ):
        await batches.stream_batch_status("batch-1", current_user=_user())

    assert exc_info.value.status_code == 404
    acquire_slot.assert_not_awaited()


@pytest.mark.asyncio
async def test_stream_batch_status_releases_sse_slot_if_response_creation_fails():
    lease = Mock()

    def _raise_create_sse_response(_event_generator, **_kwargs):
        raise RuntimeError("response setup failed")

    with (
        patch.object(batches, "get_status", new=AsyncMock(return_value=_job(canonical_test_user_id("auth0|owner")))),
        patch("framework.streaming.capacity.try_acquire_sse_slot", new=AsyncMock(return_value=lease)),
        patch.object(batches, "create_sse_response", new=_raise_create_sse_response),
        pytest.raises(RuntimeError, match="response setup failed"),
    ):
        await batches.stream_batch_status("batch-1", current_user=_user())

    lease.release.assert_called_once_with()


@pytest.mark.asyncio
async def test_get_batch_status_redacts_internal_and_secret_metadata():
    job = _job(canonical_test_user_id("auth0|owner"))
    job["metadata"] = {
        "tenant_id": "tenant-a",
        "operation": "label",
        "budget_context": {"provider": "private-funder"},
        "config": {
            "webhook_url": "https://example.com/webhooks/agentflow/batches",
            "webhook_secret": "whsec_private",
            "managed_by": "request_task",
        },
    }

    with patch.object(batches, "get_status", new=AsyncMock(return_value=job)):
        response = await batches.get_batch_status("batch-1", current_user=_user())

    assert response.metadata == {
        "tenant_id": "tenant-a",
        "operation": "label",
        "config": {"webhook_url": "https://example.com/webhooks/agentflow/batches"},
    }


@pytest.mark.asyncio
async def test_get_batch_status_redacts_internal_knowledge_base_scope_projection():
    scope = {
        "authority": {"selected_path": [{"provider": "fabrikam", "scope_type": "account", "scope_id": "a"}]},
        "effective_kb_ids": ["visible-kb", "foreign-kb"],
        "bound_kb_ids": ["hidden-kb"],
    }
    job = _job(canonical_test_user_id("auth0|owner"))
    job["metadata"] = {
        "tenant_id": "tenant-a",
        "knowledge_base_scope": scope,
        "config": {
            "operation": "sub_agent_async",
            "knowledge_base_scope": scope,
            "request_context": {"knowledge_base_scope": scope, "locale": "en"},
            "tool_runtime": {"knowledge_base_scope": scope, "tool_call_id": "call-1"},
        },
    }

    with patch.object(batches, "get_status", new=AsyncMock(return_value=job)):
        response = await batches.get_batch_status("batch-1", current_user=_user())

    assert response.metadata == {
        "tenant_id": "tenant-a",
        "config": {
            "operation": "sub_agent_async",
            "request_context": {"locale": "en"},
            "tool_runtime": {"tool_call_id": "call-1"},
        },
    }
    assert "foreign-kb" not in str(response.metadata)
    assert "hidden-kb" not in str(response.metadata)


@pytest.mark.asyncio
async def test_create_batch_forwards_idempotency_key():
    request = CompletionRequest(items=[{"content": "hello"}])
    submit_async_operation = AsyncMock(return_value=OperationJobResponse(id="batch-1", total_items=1))

    with patch.object(batches, "submit_async_operation", new=submit_async_operation):
        response = await batches.create_batch(
            request,
            idempotency_key="idem-123",
            current_user=_user(),
        )

    assert response.id == "batch-1"
    submit_async_operation.assert_awaited_once_with(
        request,
        _user(),
        idempotency_key="idem-123",
    )


@pytest.mark.asyncio
async def test_upload_batch_file_reuses_canonical_file_upload_handler():
    file = UploadFile(filename="items.jsonl", file=BytesIO(b'{"content":"hello"}\n'))
    submit_batch_upload = AsyncMock(return_value=OperationJobResponse(id="batch-1", total_items=1))

    with patch.object(batches, "submit_uploaded_batch_file", new=submit_batch_upload):
        response = await batches.upload_batch_file(
            file=file,
            operation="classify",
            categories="sales,support",
            multi_label=True,
            fields='[{"name":"category"}]',
            current_user=_user(),
        )

    assert response.id == "batch-1"
    submit_batch_upload.assert_awaited_once()
    kwargs = submit_batch_upload.await_args.kwargs
    assert kwargs["file"] is file
    assert kwargs["operation"] == "classify"
    assert kwargs["categories"] == "sales,support"
    assert kwargs["multi_label"] is True
    assert kwargs["fields"] == '[{"name":"category"}]'
    assert kwargs["current_user"] == _user()


@pytest.mark.asyncio
async def test_get_batch_output_includes_pagination_metadata():
    results = [
        {"index": 2, "status": "completed", "result": {"label": "Support"}},
        {"index": 3, "status": "completed", "result": {"label": "Sales"}},
    ]
    with (
        patch.object(batches, "get_status", new=AsyncMock(return_value=_job(canonical_test_user_id("auth0|owner")))),
        patch.object(batches, "get_results", new=AsyncMock(return_value=results)) as get_results,
        patch.object(batches, "count_results", new=AsyncMock(return_value=5)),
    ):
        response = await batches.get_batch_output(
            "batch-1",
            format="json",
            offset=2,
            limit=2,
            current_user=_user(),
        )

    get_results.assert_awaited_once_with("batch-1", offset=2, limit=2)
    assert response.results == results
    assert response.total == 5
    assert response.has_more is True
    assert response.next_offset == 4


@pytest.mark.asyncio
async def test_get_batch_output_advances_cursor_by_actual_page_size():
    """Concurrent deletions can produce a short page even when more rows exist.

    The cursor must advance by `len(results)`, not by the requested `limit`,
    or the next request would skip the gap left by the missing rows.
    """
    results = [{"index": 0, "status": "completed", "result": {"label": "Support"}}]
    with (
        patch.object(batches, "get_status", new=AsyncMock(return_value=_job(canonical_test_user_id("auth0|owner")))),
        patch.object(batches, "get_results", new=AsyncMock(return_value=results)),
        patch.object(batches, "count_results", new=AsyncMock(return_value=10)),
    ):
        response = await batches.get_batch_output(
            "batch-1",
            format="json",
            offset=0,
            limit=5,
            current_user=_user(),
        )

    assert response.has_more is True
    assert response.next_offset == 1


@pytest.mark.asyncio
async def test_list_batches_filters_to_current_user_and_paginates():
    list_jobs = AsyncMock(return_value=([_job(canonical_test_user_id("auth0|owner"))], 3))

    with patch.object(batches, "list_jobs", new=list_jobs):
        response = await batches.list_batches(
            status="completed",
            operation="classify",
            offset=1,
            limit=1,
            current_user=_user(),
        )

    # The endpoint normalizes "classify" → "label" before filtering so the
    # query matches what `CompletionRequest.normalize_operation` writes at
    # submission time. The test caller passes the alias, but the mock sees
    # the canonical name.
    list_jobs.assert_awaited_once_with(
        user_id=canonical_test_user_id("auth0|owner"),
        tenant_id="tenant-a",
        status="completed",
        operation="label",
        offset=1,
        limit=1,
    )
    assert [job.id for job in response.jobs] == ["batch-1"]
    assert response.total == 3
    assert response.has_more is True
    assert response.next_offset == 2


@pytest.mark.asyncio
async def test_list_batches_advances_cursor_by_actual_page_size():
    """Short page from concurrent deletes must not create a cursor gap."""
    list_jobs = AsyncMock(return_value=([_job(canonical_test_user_id("auth0|owner"))], 7))

    with patch.object(batches, "list_jobs", new=list_jobs):
        response = await batches.list_batches(
            offset=0,
            limit=4,
            current_user=_user(),
        )

    assert response.has_more is True
    assert response.next_offset == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["deleted", "missing", "pending_writes", "requeued"])
async def test_delete_batch_maps_current_locked_deletion_result(result):
    conflict = (
        batches.BatchJobDeletionConflict(
            "Job has pending or invalid protected writes; deletion is blocked"
            if result == "pending_writes"
            else "Cancel the batch before deleting it"
        )
        if result in {"pending_writes", "requeued"}
        else None
    )
    delete_job = AsyncMock(return_value=result != "missing", side_effect=conflict)

    with (
        patch.object(batches, "get_status", new=AsyncMock(return_value=_job(canonical_test_user_id("auth0|owner")))),
        patch.object(batches, "delete_job", new=delete_job),
    ):
        if result == "deleted":
            response = await batches.delete_batch("batch-1", current_user=_user())
            assert response.status_code == 204
        else:
            with pytest.raises(HTTPException) as exc_info:
                await batches.delete_batch("batch-1", current_user=_user())
            assert exc_info.value.status_code == (404 if result == "missing" else 409)
            assert exc_info.value.detail == ("Job not found" if result == "missing" else str(conflict))

    delete_job.assert_awaited_once_with("batch-1")


@pytest.mark.asyncio
async def test_delete_batch_rejects_active_job_without_deleting():
    job = _job(canonical_test_user_id("auth0|owner"))
    job["status"] = "processing"
    delete_job = AsyncMock(return_value=True)

    with (
        patch.object(batches, "get_status", new=AsyncMock(return_value=job)),
        patch.object(batches, "delete_job", new=delete_job),
        pytest.raises(HTTPException) as exc_info,
    ):
        await batches.delete_batch("batch-1", current_user=_user())

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "Cancel the batch before deleting it"
    delete_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_submission_unknown_batch_cannot_be_cancelled() -> None:
    job = _job()
    job["status"] = "submission_unknown"
    mark_cancelled = AsyncMock()
    with (
        patch.object(batches, "get_status", new=AsyncMock(return_value=job)),
        patch.object(batches, "mark_cancelled", new=mark_cancelled),
        pytest.raises(HTTPException) as exc_info,
    ):
        await batches.cancel_batch("batch-1", current_user=_user())

    assert exc_info.value.status_code == 409
    mark_cancelled.assert_not_awaited()


@pytest.mark.asyncio
async def test_submission_unknown_batch_cannot_be_retried() -> None:
    job = _job()
    job["status"] = "submission_unknown"
    get_failed_items = AsyncMock()
    with (
        patch.object(batches, "get_status", new=AsyncMock(return_value=job)),
        patch.object(batches, "get_failed_items", new=get_failed_items),
        pytest.raises(HTTPException) as exc_info,
    ):
        await batches.retry_failed_batch_items("batch-1", current_user=_user())

    assert exc_info.value.status_code == 409
    get_failed_items.assert_not_awaited()


@pytest.mark.asyncio
async def test_submission_unknown_batch_cannot_be_deleted() -> None:
    job = _job()
    job["status"] = "submission_unknown"
    delete_job = AsyncMock()
    with (
        patch.object(batches, "get_status", new=AsyncMock(return_value=job)),
        patch.object(batches, "delete_job", new=delete_job),
        pytest.raises(HTTPException) as exc_info,
    ):
        await batches.delete_batch("batch-1", current_user=_user())

    assert exc_info.value.status_code == 409
    delete_job.assert_not_awaited()
