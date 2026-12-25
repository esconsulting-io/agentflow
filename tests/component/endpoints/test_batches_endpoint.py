"""Focused ownership tests for batch endpoints."""

from __future__ import annotations

from datetime import UTC, datetime
from io import BytesIO
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException, UploadFile
import pytest

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints import batches
from agentflow_core.batch.job_listing import JobListPosition
from agentflow_core.batch.models import CompletionRequest, OperationJobResponse
from agentflow_core.identity.principal import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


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


async def test_get_batch_status_hides_missing_owner_job():
    with (
        patch.object(batches, "get_status", new=AsyncMock(return_value=_job(None))),
        pytest.raises(HTTPException) as exc_info,
    ):
        await batches.get_batch_status("batch-1", current_user=_user())

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Job not found"


@pytest.mark.parametrize("metadata", [None, {"operation": "metadata-without-tenant"}])
async def test_get_batch_status_allows_owner_job_without_tenant_metadata(metadata):
    job = _job(canonical_test_user_id("auth0|owner"))
    job["metadata"] = metadata
    with patch.object(batches, "get_status", new=AsyncMock(return_value=job)):
        response = await batches.get_batch_status("batch-1", current_user=_user())

    assert response.id == "batch-1"
    assert response.created_by_user_id == canonical_test_user_id("auth0|owner")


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


async def test_get_batch_status_allows_owner():
    with patch.object(batches, "get_status", new=AsyncMock(return_value=_job(canonical_test_user_id("auth0|owner")))):
        response = await batches.get_batch_status("batch-1", current_user=_user())

    assert response.id == "batch-1"
    assert response.created_by_user_id == canonical_test_user_id("auth0|owner")


@pytest.mark.parametrize("owner", ["owner", "other-user"])
async def test_kb_upload_status_exposes_extraction_outcomes_only_to_owner(owner):
    job = _job(canonical_test_user_id(f"auth0|{owner}"))
    job.update(total_items=3, processed_items=3)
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
        patch("agentflow_core.streaming.capacity.try_acquire_sse_slot", new=acquire_slot),
        patch.object(batches, "create_sse_response", new=_create_sse_response),
    ):
        stream = await batches.stream_batch_status("batch-1", poll_interval=0.001, current_user=_user())
        events = [event async for event in stream]

    acquire_slot.assert_awaited_once_with(tenant_id="tenant-a", user_id=canonical_test_user_id("auth0|owner"))
    assert [event["status"] for event in events] == ["processing", "completed"]
    assert events[0]["type"] == "batch.status"
    assert events[0]["job"]["progress"] == {"processed": 1, "total": 1, "percent": 100.0}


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


async def test_stream_batch_status_hides_non_owner_before_acquiring_sse_slot():
    acquire_slot = AsyncMock(return_value=True)
    with (
        patch.object(
            batches, "get_status", new=AsyncMock(return_value=_job(canonical_test_user_id("auth0|someone_else")))
        ),
        patch("agentflow_core.streaming.capacity.try_acquire_sse_slot", new=acquire_slot),
        pytest.raises(HTTPException) as exc_info,
    ):
        await batches.stream_batch_status("batch-1", current_user=_user())

    assert exc_info.value.status_code == 404
    acquire_slot.assert_not_awaited()


async def test_stream_batch_status_releases_sse_slot_if_response_creation_fails():
    lease = Mock()

    def _raise_create_sse_response(_event_generator, **_kwargs):
        raise RuntimeError("response setup failed")

    with (
        patch.object(batches, "get_status", new=AsyncMock(return_value=_job(canonical_test_user_id("auth0|owner")))),
        patch("agentflow_core.streaming.capacity.try_acquire_sse_slot", new=AsyncMock(return_value=lease)),
        patch.object(batches, "create_sse_response", new=_raise_create_sse_response),
        pytest.raises(RuntimeError, match="response setup failed"),
    ):
        await batches.stream_batch_status("batch-1", current_user=_user())

    lease.release.assert_called_once_with()


async def test_get_batch_status_redacts_internal_and_secret_metadata():
    job = _job(canonical_test_user_id("auth0|owner"))
    job["metadata"] = {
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
        "operation": "label",
        "config": {"webhook_url": "https://example.com/webhooks/agentflow/batches"},
    }


async def test_get_batch_status_redacts_internal_knowledge_base_scope_projection():
    scope = {
        "authority": {"selected_path": [{"provider": "fabrikam", "scope_type": "account", "scope_id": "a"}]},
        "effective_kb_ids": ["visible-kb", "foreign-kb"],
        "bound_kb_ids": ["hidden-kb"],
    }
    job = _job(canonical_test_user_id("auth0|owner"))
    job["metadata"] = {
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
        "config": {
            "operation": "sub_agent_async",
            "request_context": {"locale": "en"},
            "tool_runtime": {"tool_call_id": "call-1"},
        },
    }
    assert "foreign-kb" not in str(response.metadata)
    assert "hidden-kb" not in str(response.metadata)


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


def _result(index: int) -> dict:
    return {"index": index, "status": "completed", "result": {"label": f"label-{index}"}}


async def test_get_batch_output_pages_by_item_index_cursor():
    """Each page resumes after the previous page's last item_index; the cursor is bound to its batch."""
    stored = [_result(index) for index in range(3)]

    async def _get_results(
        job_id: str, *, limit: int, after_index: int | None = None, legacy_offset: int = 0
    ) -> list[dict]:
        return [row for row in stored if after_index is None or row["index"] > after_index][legacy_offset:][:limit]

    get_results = AsyncMock(side_effect=_get_results)
    with (
        patch.object(batches, "get_status", new=AsyncMock(return_value=_job(canonical_test_user_id("auth0|owner")))),
        patch.object(batches, "get_results", new=get_results),
        patch.object(batches, "count_results", new=AsyncMock(return_value=3)),
    ):
        first = await batches.get_batch_output(
            "batch-1", format="json", offset=0, cursor=None, limit=2, current_user=_user()
        )
        second = await batches.get_batch_output(
            "batch-1", format="json", offset=0, cursor=first.next_cursor, limit=2, current_user=_user()
        )
        jsonl = await batches.get_batch_output(
            "batch-1", format="jsonl", offset=0, cursor=None, limit=2, current_user=_user()
        )
        with pytest.raises(ApiError) as mismatched:
            await batches.get_batch_output(
                "batch-2", format="json", offset=0, cursor=first.next_cursor, limit=2, current_user=_user()
            )

    assert [row["index"] for row in first.results] == [0, 1]
    assert first.total == 3
    assert first.has_more is True
    assert [row["index"] for row in second.results] == [2]
    assert second.has_more is False
    assert second.next_cursor is None
    assert get_results.await_args_list[0].kwargs == {"limit": 3, "after_index": None, "legacy_offset": 0}
    assert get_results.await_args_list[1].kwargs == {"limit": 3, "after_index": 1, "legacy_offset": 0}
    assert (first.offset, first.next_offset, second.next_offset) == (0, 2, None)
    assert jsonl.headers["X-Next-Cursor"] == first.next_cursor
    assert mismatched.value.status_code == 400


async def test_get_batch_output_serves_legacy_offset_pages_for_one_release():
    """An old client's offset page skips that many items and gets ``next_offset``; offset with a cursor is a 400."""
    stored = [_result(index) for index in range(5)]

    async def _get_results(
        job_id: str, *, limit: int, after_index: int | None = None, legacy_offset: int = 0
    ) -> list[dict]:
        return [row for row in stored if after_index is None or row["index"] > after_index][legacy_offset:][:limit]

    get_results = AsyncMock(side_effect=_get_results)
    with (
        patch.object(batches, "get_status", new=AsyncMock(return_value=_job(canonical_test_user_id("auth0|owner")))),
        patch.object(batches, "get_results", new=get_results),
        patch.object(batches, "count_results", new=AsyncMock(return_value=5)),
    ):
        middle = await batches.get_batch_output(
            "batch-1", format="json", offset=2, cursor=None, limit=2, current_user=_user()
        )
        last = await batches.get_batch_output(
            "batch-1", format="json", offset=4, cursor=None, limit=2, current_user=_user()
        )
        with pytest.raises(ApiError) as both:
            await batches.get_batch_output(
                "batch-1", format="json", offset=2, cursor=middle.next_cursor, limit=2, current_user=_user()
            )

    assert [row["index"] for row in middle.results] == [2, 3]
    assert (middle.offset, middle.has_more, middle.next_offset) == (2, True, 4)
    assert [row["index"] for row in last.results] == [4]
    assert (last.offset, last.has_more, last.next_offset) == (4, False, None)
    assert get_results.await_args_list[0].kwargs == {"limit": 3, "after_index": None, "legacy_offset": 2}
    assert both.value.status_code == 400
    assert get_results.await_count == 2


async def test_list_batches_pages_by_created_at_id_cursor():
    """The next page resumes after the last job's (created_at, id); a cursor cannot be reused across filters."""
    newer = {**_job(), "id": "batch-2"}
    older = {**_job(), "id": "batch-1"}
    list_jobs = AsyncMock(side_effect=[([newer, older], 3), ([older], 3)])

    with patch.object(batches, "list_jobs", new=list_jobs):
        first = await batches.list_batches(
            status="completed", operation="classify", offset=0, cursor=None, limit=1, current_user=_user()
        )
        second = await batches.list_batches(
            status="completed", operation="classify", offset=0, cursor=first.next_cursor, limit=1, current_user=_user()
        )
        with pytest.raises(ApiError) as mismatched:
            await batches.list_batches(
                status="failed", operation="classify", offset=0, cursor=first.next_cursor, limit=1, current_user=_user()
            )

    # The endpoint normalizes "classify" → "label" before filtering so the
    # query matches what `CompletionRequest.normalize_operation` writes at
    # submission time.
    assert list_jobs.await_args_list[0].kwargs == {
        "user_id": canonical_test_user_id("auth0|owner"),
        "status": "completed",
        "operation": "label",
        "after": None,
        "limit": 2,
        "legacy_offset": 0,
    }
    assert list_jobs.await_args_list[1].kwargs["after"] == JobListPosition(
        created_at=datetime(2026, 4, 25, tzinfo=UTC), id="batch-2"
    )
    assert [job.id for job in first.jobs] == ["batch-2"]
    assert first.total == 3
    assert first.has_more is True
    assert [job.id for job in second.jobs] == ["batch-1"]
    assert second.next_cursor is None
    assert mismatched.value.status_code == 400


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
