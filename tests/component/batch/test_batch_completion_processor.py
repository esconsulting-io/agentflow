from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

import pytest

from framework.batch.processor import process_batch_job, process_kb_ingest_job, process_tool_job
from framework.llm.task_executor import OperationConfig
from framework.models.executable import Event, EventType
from framework.tools.runtime_context import ToolRuntimeSnapshot


def _pending_from_payload(request_payload: dict) -> list[SimpleNamespace]:
    return [SimpleNamespace(index=index, data=item) for index, item in enumerate(request_payload["items"])]


def _pending_fetcher(items: list[SimpleNamespace]):
    remaining = list(items)

    async def _fetch(_job_id: str, limit: int | None = None):
        fetch_limit = len(remaining) if limit is None else limit
        chunk = remaining[:fetch_limit]
        del remaining[:fetch_limit]
        return chunk

    return _fetch


@pytest.mark.asyncio
async def test_process_batch_job_persists_chunks_and_refreshes_processing_lease():
    request_payload = {
        "operation": "run",
        "items": [{"content": f"item {index}"} for index in range(101)],
        "max_concurrent": 1,
    }

    async def fake_execute_operation(
        config: OperationConfig,
        *,
        tenant_id: str | None,
        max_concurrent: int,
        cancellation_token: asyncio.Event,
        usage_event_keys: list[str | None],
    ) -> list[dict]:
        assert tenant_id == "tenant_a"
        assert max_concurrent == 1
        assert not cancellation_token.is_set()
        expected_offset = 0 if config.items[0].payload["content"] == "item 0" else 100
        assert usage_event_keys == [
            f"batch_usage_job_123_{expected_offset + index}" for index in range(len(config.items))
        ]
        return [
            {
                "index": index,
                "success": True,
                "result": {"content": item.payload["content"]},
                "error": None,
            }
            for index, item in enumerate(config.items)
        ]

    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.register_call", new=AsyncMock(return_value=asyncio.Event())),
        patch("framework.batch.processor.deregister_call", new=AsyncMock()),
        patch(
            "framework.batch.processor.get_pending_items",
            new=_pending_fetcher(_pending_from_payload(request_payload)),
        ),
        patch("framework.batch.processor.execute_operation", new=fake_execute_operation),
        patch("framework.batch.processor.save_results", new=AsyncMock()) as save_results,
        patch("framework.batch.processor.refresh_processing_lease", new=AsyncMock(return_value=True)) as refresh_lease,
        patch("framework.batch.processor.mark_completed", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor._deliver_batch_webhook", new=AsyncMock()),
    ):
        await process_batch_job("job_123", request_payload, tenant_id="tenant_a", user_id="auth0|user_123")

    assert save_results.await_count == 2
    first_chunk = save_results.await_args_list[0].args[1]
    second_chunk = save_results.await_args_list[1].args[1]
    assert len(first_chunk) == 100
    assert len(second_chunk) == 1
    assert first_chunk[0]["index"] == 0
    assert second_chunk[0]["index"] == 100
    refresh_lease.assert_has_awaits([call("job_123"), call("job_123")])


async def _stub_execute_operation(
    config: OperationConfig,
    *,
    tenant_id: str | None,
    max_concurrent: int,
    cancellation_token: asyncio.Event,
    usage_event_keys: list[str | None],
) -> list[dict]:
    assert usage_event_keys == [
        f"batch_usage_job_skip_{index}" for index in range(len(config.items))
    ] or usage_event_keys == [f"batch_usage_job_cancel_{index}" for index in range(len(config.items))]
    return [
        {"index": index, "success": True, "result": {"content": item.payload["content"]}, "error": None}
        for index, item in enumerate(config.items)
    ]


@pytest.mark.asyncio
async def test_process_batch_job_skips_completed_webhook_when_mark_completed_returns_false_and_not_cancelled():
    """If `mark_completed` can't advance the row (deleted or unexpected
    status) we must not lie to the webhook caller — no `completed`
    webhook should fire."""
    request_payload = {"operation": "run", "items": [{"content": "x"}], "max_concurrent": 1}
    deliver_webhook = AsyncMock()

    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.register_call", new=AsyncMock(return_value=asyncio.Event())),
        patch("framework.batch.processor.deregister_call", new=AsyncMock()),
        patch(
            "framework.batch.processor.get_pending_items",
            new=_pending_fetcher(_pending_from_payload(request_payload)),
        ),
        patch("framework.batch.processor.execute_operation", new=_stub_execute_operation),
        patch("framework.batch.processor.save_results", new=AsyncMock()),
        patch("framework.batch.processor.refresh_processing_lease", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.mark_completed", new=AsyncMock(return_value=False)),
        patch("framework.batch.processor.get_status", new=AsyncMock(return_value={"status": "failed"})),
        patch("framework.batch.processor._deliver_batch_webhook", new=deliver_webhook),
    ):
        await process_batch_job("job_skip", request_payload, tenant_id="tenant_a", user_id="auth0|user_123")

    deliver_webhook.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_batch_job_skips_completed_webhook_when_job_already_cancelled():
    """User-initiated cancellation racing the final chunk should still
    be silent — no `completed` webhook."""
    request_payload = {"operation": "run", "items": [{"content": "x"}], "max_concurrent": 1}
    deliver_webhook = AsyncMock()

    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.register_call", new=AsyncMock(return_value=asyncio.Event())),
        patch("framework.batch.processor.deregister_call", new=AsyncMock()),
        patch(
            "framework.batch.processor.get_pending_items",
            new=_pending_fetcher(_pending_from_payload(request_payload)),
        ),
        patch("framework.batch.processor.execute_operation", new=_stub_execute_operation),
        patch("framework.batch.processor.save_results", new=AsyncMock()),
        patch("framework.batch.processor.refresh_processing_lease", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.mark_completed", new=AsyncMock(return_value=False)),
        patch("framework.batch.processor.get_status", new=AsyncMock(return_value={"status": "cancelled"})),
        patch("framework.batch.processor._deliver_batch_webhook", new=deliver_webhook),
    ):
        await process_batch_job("job_cancel", request_payload, tenant_id="tenant_a", user_id="auth0|user_123")

    deliver_webhook.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_batch_job_aborts_chunk_after_per_chunk_timeout(monkeypatch):
    """If `execute_operation` hangs on a single chunk, the per-chunk
    `asyncio.wait_for` must fire so the worker thread doesn't block
    forever. The job is then marked failed with a descriptive timeout
    message — `str(asyncio.TimeoutError())` is the empty string, so
    the explicit handler is what makes the persisted error meaningful
    to operators."""
    request_payload = {"operation": "run", "items": [{"content": "x"}], "max_concurrent": 1}

    # Force an extremely short timeout so the test runs in milliseconds.
    monkeypatch.setattr("framework.batch.processor.BATCH_CHUNK_TIMEOUT_SECONDS", 0.05)

    async def _hang(*_args, **_kwargs):
        await asyncio.sleep(5)
        return []

    mark_failed_mock = AsyncMock(return_value=True)

    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.register_call", new=AsyncMock(return_value=asyncio.Event())),
        patch("framework.batch.processor.deregister_call", new=AsyncMock()),
        patch(
            "framework.batch.processor.get_pending_items",
            new=_pending_fetcher(_pending_from_payload(request_payload)),
        ),
        patch("framework.batch.processor.execute_operation", new=_hang),
        patch("framework.batch.processor.save_results", new=AsyncMock()),
        patch("framework.batch.processor.refresh_processing_lease", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.mark_completed", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.mark_failed", new=mark_failed_mock),
        patch("framework.batch.processor._deliver_batch_webhook", new=AsyncMock()),
    ):
        await process_batch_job("job_hang", request_payload, tenant_id="tenant_a", user_id="auth0|user_123")

    mark_failed_mock.assert_awaited_once()
    args, _ = mark_failed_mock.await_args
    assert args[0] == "job_hang"
    # `str(asyncio.TimeoutError())` is the empty string — without the
    # explicit handler, operators see a blank error column. Assert the
    # persisted message is non-empty and identifies the timeout cause.
    persisted_error = args[1]
    assert isinstance(persisted_error, str)
    assert persisted_error
    assert "timed out" in persisted_error.lower()


@pytest.mark.asyncio
async def test_process_batch_job_timeout_fires_failed_webhook(monkeypatch):
    """The explicit timeout handler must still emit the `failed`
    webhook so external systems learn about the chunk-level abort."""
    request_payload = {
        "operation": "run",
        "items": [{"content": "x"}],
        "max_concurrent": 1,
        "webhook_url": "https://example.test/hook",
    }

    monkeypatch.setattr("framework.batch.processor.BATCH_CHUNK_TIMEOUT_SECONDS", 0.05)

    async def _hang(*_args, **_kwargs):
        await asyncio.sleep(5)
        return []

    deliver_webhook = AsyncMock()

    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.register_call", new=AsyncMock(return_value=asyncio.Event())),
        patch("framework.batch.processor.deregister_call", new=AsyncMock()),
        patch(
            "framework.batch.processor.get_pending_items",
            new=_pending_fetcher(_pending_from_payload(request_payload)),
        ),
        patch("framework.batch.processor.execute_operation", new=_hang),
        patch("framework.batch.processor.save_results", new=AsyncMock()),
        patch("framework.batch.processor.refresh_processing_lease", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.mark_completed", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.mark_failed", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor._deliver_batch_webhook", new=deliver_webhook),
    ):
        await process_batch_job("job_hang_webhook", request_payload, tenant_id="tenant_a", user_id="auth0|user_123")

    deliver_webhook.assert_awaited_once()
    kwargs = deliver_webhook.await_args.kwargs
    assert kwargs["status"] == "failed"
    assert kwargs["job_id"] == "job_hang_webhook"


@pytest.mark.asyncio
async def test_process_batch_job_timeout_webhook_uses_hydrated_worker_payload(monkeypatch):
    request_payload = {
        "operation": "run",
        "max_concurrent": 1,
        "webhook_url": "https://example.test/hook",
    }
    pending_items = [SimpleNamespace(index=0, data={"content": "x"})]

    monkeypatch.setattr("framework.batch.processor.BATCH_CHUNK_TIMEOUT_SECONDS", 0.05)

    async def _hang(*_args, **_kwargs):
        await asyncio.sleep(5)
        return []

    deliver_webhook = AsyncMock()

    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.register_call", new=AsyncMock(return_value=asyncio.Event())),
        patch("framework.batch.processor.deregister_call", new=AsyncMock()),
        patch("framework.batch.processor.get_pending_items", new=_pending_fetcher(pending_items)),
        patch("framework.batch.processor.execute_operation", new=_hang),
        patch("framework.batch.processor.save_results", new=AsyncMock()),
        patch("framework.batch.processor.refresh_processing_lease", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.mark_completed", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.mark_failed", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor._deliver_batch_webhook", new=deliver_webhook),
    ):
        await process_batch_job(
            "job_hang_webhook_worker_payload",
            request_payload,
            tenant_id="tenant_a",
            user_id="auth0|user_123",
        )

    deliver_webhook.assert_awaited_once()
    kwargs = deliver_webhook.await_args.kwargs
    assert kwargs["status"] == "failed"
    assert kwargs["request"].items[0].content == "x"


@pytest.mark.asyncio
async def test_process_batch_job_resumes_only_pending_items_from_checkpoint():
    request_payload = {
        "operation": "run",
        "items": [{"content": "already done"}, {"content": "pending one"}, {"content": "pending two"}],
        "max_concurrent": 1,
    }
    pending_items = [
        SimpleNamespace(index=1, data={"content": "pending one"}),
        SimpleNamespace(index=2, data={"content": "pending two"}),
    ]
    seen_contents: list[str] = []

    async def fake_execute_operation(
        config: OperationConfig,
        *,
        tenant_id: str | None,
        max_concurrent: int,
        cancellation_token: asyncio.Event,
        usage_event_keys: list[str | None],
    ) -> list[dict]:
        seen_contents.extend(item.payload["content"] for item in config.items)
        assert usage_event_keys == ["batch_usage_job_resume_1", "batch_usage_job_resume_2"]
        return [
            {
                "index": index,
                "success": True,
                "result": {"content": item.payload["content"]},
                "error": None,
            }
            for index, item in enumerate(config.items)
        ]

    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.register_call", new=AsyncMock(return_value=asyncio.Event())),
        patch("framework.batch.processor.deregister_call", new=AsyncMock()),
        patch("framework.batch.processor.get_pending_items", new=_pending_fetcher(pending_items)),
        patch("framework.batch.processor.execute_operation", new=fake_execute_operation),
        patch("framework.batch.processor.save_results", new=AsyncMock()) as save_results,
        patch("framework.batch.processor.refresh_processing_lease", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.mark_completed", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor._deliver_batch_webhook", new=AsyncMock()),
    ):
        await process_batch_job("job_resume", request_payload, tenant_id="tenant_a", user_id="auth0|user_123")

    assert seen_contents == ["pending one", "pending two"]
    saved_records = save_results.await_args.args[1]
    assert [record["index"] for record in saved_records] == [1, 2]


@pytest.mark.asyncio
async def test_process_batch_job_fails_incomplete_chunk_without_false_completion():
    request_payload = {
        "operation": "run",
        "items": [{"content": "one"}, {"content": "two"}],
        "max_concurrent": 2,
    }

    async def incomplete_execute_operation(*_args, **_kwargs) -> list[dict]:
        return [
            {
                "index": 0,
                "success": True,
                "result": {"content": "one"},
                "error": None,
            }
        ]

    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.register_call", new=AsyncMock(return_value=asyncio.Event())),
        patch("framework.batch.processor.deregister_call", new=AsyncMock()),
        patch(
            "framework.batch.processor.get_pending_items",
            new=_pending_fetcher(_pending_from_payload(request_payload)),
        ),
        patch("framework.batch.processor.execute_operation", new=incomplete_execute_operation),
        patch("framework.batch.processor.save_results", new=AsyncMock()) as save_results,
        patch("framework.batch.processor.refresh_processing_lease", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.mark_completed", new=AsyncMock(return_value=True)) as mark_completed,
        patch("framework.batch.processor.mark_failed", new=AsyncMock(return_value=True)) as mark_failed,
        patch("framework.batch.processor._deliver_batch_webhook", new=AsyncMock()),
    ):
        await process_batch_job("job_incomplete", request_payload, tenant_id="tenant_a", user_id="auth0|user_123")

    save_results.assert_not_awaited()
    mark_completed.assert_not_awaited()
    mark_failed.assert_awaited_once()
    assert "incomplete chunk results" in mark_failed.await_args.args[1]


@pytest.mark.asyncio
async def test_process_batch_job_fails_when_item_checkpoints_are_missing():
    request_payload = {
        "operation": "run",
        "max_concurrent": 1,
    }

    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.register_call", new=AsyncMock(return_value=asyncio.Event())),
        patch("framework.batch.processor.deregister_call", new=AsyncMock()),
        patch("framework.batch.processor.get_pending_items", new=AsyncMock(return_value=[])),
        patch("framework.batch.processor.count_item_statuses", new=AsyncMock(return_value={})),
        patch("framework.batch.processor.execute_operation", new=AsyncMock()) as execute_operation,
        patch("framework.batch.processor.save_results", new=AsyncMock()) as save_results,
        patch("framework.batch.processor.mark_completed", new=AsyncMock()) as mark_completed,
        patch("framework.batch.processor.mark_failed", new=AsyncMock(return_value=True)) as mark_failed,
        patch("framework.batch.processor._deliver_batch_webhook", new=AsyncMock()) as deliver_webhook,
    ):
        await process_batch_job("job_missing_items", request_payload, tenant_id="tenant_a", user_id="auth0|user_123")

    execute_operation.assert_not_awaited()
    save_results.assert_not_awaited()
    mark_completed.assert_not_awaited()
    mark_failed.assert_awaited_once_with("job_missing_items", "Batch job has no item checkpoints to process")
    assert deliver_webhook.await_args.kwargs["status"] == "failed"


@pytest.mark.asyncio
async def test_process_batch_job_fails_recovered_all_failed_item_checkpoints():
    request_payload = {
        "operation": "run",
        "max_concurrent": 1,
    }

    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.register_call", new=AsyncMock(return_value=asyncio.Event())),
        patch("framework.batch.processor.deregister_call", new=AsyncMock()),
        patch("framework.batch.processor.get_pending_items", new=AsyncMock(return_value=[])),
        patch("framework.batch.processor.count_item_statuses", new=AsyncMock(return_value={"failed": 2})),
        patch("framework.batch.processor.execute_operation", new=AsyncMock()) as execute_operation,
        patch("framework.batch.processor.save_results", new=AsyncMock()) as save_results,
        patch("framework.batch.processor.mark_completed", new=AsyncMock()) as mark_completed,
        patch("framework.batch.processor.mark_failed", new=AsyncMock(return_value=True)) as mark_failed,
        patch("framework.batch.processor._deliver_batch_webhook", new=AsyncMock()) as deliver_webhook,
    ):
        await process_batch_job("job_all_failed", request_payload, tenant_id="tenant_a", user_id="auth0|user_123")

    execute_operation.assert_not_awaited()
    save_results.assert_not_awaited()
    mark_completed.assert_not_awaited()
    mark_failed.assert_awaited_once_with("job_all_failed", "All 2 items failed")
    assert deliver_webhook.await_args.kwargs["status"] == "failed"


class _SlowSuccessTool:
    async def run(self, **_kwargs):  # type: ignore[override]
        await asyncio.sleep(0.05)
        yield Event(type=EventType.END, call_id="tool_call_heartbeat", content={"result": {"ok": True}})


@pytest.mark.asyncio
async def test_process_tool_job_refreshes_processing_lease_while_running(monkeypatch):
    monkeypatch.setattr("framework.batch.processor.ASYNC_JOB_HEARTBEAT_INTERVAL_SECONDS", 0.01)

    with (
        patch("framework.batch.processor.register_call", new=AsyncMock(return_value=asyncio.Event())),
        patch("framework.batch.processor.deregister_call", new=AsyncMock()),
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.save_results", new=AsyncMock()),
        patch("framework.batch.processor.mark_completed", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.refresh_processing_lease", new=AsyncMock(return_value=True)) as refresh_lease,
        patch("framework.batch.processor.ExecutionService.update_execution_part_status", new=AsyncMock()),
    ):
        await process_tool_job(
            job_id="tool_job_heartbeat",
            tool_obj=_SlowSuccessTool(),
            raw_args="{}",
            tool_call_id="tool_call_heartbeat",
            tool_name="test_tool",
            conversation_id=None,
            message_id=None,
            parent_call_id="parent_1",
            root_call_id="root_1",
            runtime_snapshot=ToolRuntimeSnapshot(),
        )

    assert refresh_lease.await_count >= 1


@pytest.mark.asyncio
async def test_process_kb_ingest_job_uses_pending_item_checkpoints():
    fake_kb = SimpleNamespace(
        _initialized=True,
        add_content=AsyncMock(return_value={"document_id": "doc_pending"}),
    )
    pending_items = [
        SimpleNamespace(index=4, data={"s3_key": "s3://bucket/pending.pdf"}),
        SimpleNamespace(index=7, data={"s3_key": "s3://bucket/another.pdf"}),
    ]

    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.get_pending_items", new=_pending_fetcher(pending_items)),
        patch("framework.batch.processor.count_item_statuses", new=AsyncMock(return_value={"completed": 2})),
        patch("framework.batch.processor.save_results", new=AsyncMock()) as save_results,
        patch("framework.batch.processor.refresh_processing_lease", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.mark_completed", new=AsyncMock(return_value=True)) as mark_completed,
        patch("framework.batch.processor.mark_failed", new=AsyncMock()) as mark_failed,
        patch(
            "framework.knowledge.knowledge_base.KnowledgeBase.load_from_database",
            new=AsyncMock(return_value=fake_kb),
        ),
    ):
        await process_kb_ingest_job(
            "kb_job_resume",
            {"kb_id": "kb_1", "s3_keys": ["s3://bucket/already-done.pdf", "s3://bucket/legacy.pdf"]},
            tenant_id="tenant_a",
        )

    fake_kb.add_content.assert_has_awaits(
        [
            call(s3_key="s3://bucket/pending.pdf", force_reprocess=True),
            call(s3_key="s3://bucket/another.pdf", force_reprocess=True),
        ]
    )
    save_results.assert_awaited_once()
    assert [record["index"] for record in save_results.await_args.args[1]] == [4, 7]
    mark_completed.assert_awaited_once_with("kb_job_resume")
    mark_failed.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_kb_ingest_job_finalizes_terminal_checkpoint_without_reprocessing():
    fake_kb = SimpleNamespace(
        _initialized=True,
        add_content=AsyncMock(),
    )

    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.get_pending_items", new=AsyncMock(return_value=[])),
        patch("framework.batch.processor.count_item_statuses", new=AsyncMock(return_value={"completed": 2})),
        patch("framework.batch.processor.save_results", new=AsyncMock()) as save_results,
        patch("framework.batch.processor.refresh_processing_lease", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.mark_completed", new=AsyncMock(return_value=True)) as mark_completed,
        patch("framework.batch.processor.mark_failed", new=AsyncMock()) as mark_failed,
        patch(
            "framework.knowledge.knowledge_base.KnowledgeBase.load_from_database",
            new=AsyncMock(return_value=fake_kb),
        ),
    ):
        await process_kb_ingest_job("kb_job_done", {"kb_id": "kb_1"}, tenant_id="tenant_a")

    fake_kb.add_content.assert_not_awaited()
    save_results.assert_not_awaited()
    mark_completed.assert_awaited_once_with("kb_job_done")
    mark_failed.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_kb_ingest_job_fails_without_item_checkpoints():
    fake_kb = SimpleNamespace(
        _initialized=True,
        add_content=AsyncMock(),
    )

    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.get_pending_items", new=AsyncMock(return_value=[])),
        patch("framework.batch.processor.count_item_statuses", new=AsyncMock(return_value={})),
        patch("framework.batch.processor.save_results", new=AsyncMock()) as save_results,
        patch("framework.batch.processor.refresh_processing_lease", new=AsyncMock()),
        patch("framework.batch.processor.mark_completed", new=AsyncMock()) as mark_completed,
        patch("framework.batch.processor.mark_failed", new=AsyncMock()) as mark_failed,
        patch(
            "framework.knowledge.knowledge_base.KnowledgeBase.load_from_database",
            new=AsyncMock(return_value=fake_kb),
        ),
    ):
        await process_kb_ingest_job("kb_job_missing_items", {"kb_id": "kb_1"}, tenant_id="tenant_a")

    fake_kb.add_content.assert_not_awaited()
    save_results.assert_not_awaited()
    mark_completed.assert_not_awaited()
    mark_failed.assert_awaited_once_with("kb_job_missing_items", "KB ingest job has no item checkpoints to process")


@pytest.mark.asyncio
async def test_process_kb_ingest_job_stops_when_lease_is_lost():
    fake_kb = SimpleNamespace(
        _initialized=True,
        add_content=AsyncMock(return_value={"document_id": "doc_pending"}),
    )
    pending_items = [
        SimpleNamespace(index=0, data={"s3_key": "s3://bucket/one.pdf"}),
        SimpleNamespace(index=1, data={"s3_key": "s3://bucket/two.pdf"}),
    ]

    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.get_pending_items", new=_pending_fetcher(pending_items)),
        patch("framework.batch.processor.count_item_statuses", new=AsyncMock(return_value={"completed": 1})),
        patch("framework.batch.processor.save_results", new=AsyncMock()) as save_results,
        patch("framework.batch.processor.refresh_processing_lease", new=AsyncMock(return_value=False)),
        patch("framework.batch.processor.mark_completed", new=AsyncMock()) as mark_completed,
        patch("framework.batch.processor.mark_failed", new=AsyncMock()) as mark_failed,
        patch(
            "framework.knowledge.knowledge_base.KnowledgeBase.load_from_database",
            new=AsyncMock(return_value=fake_kb),
        ),
    ):
        await process_kb_ingest_job("kb_job_cancelled_mid_page", {"kb_id": "kb_1"}, tenant_id="tenant_a")

    fake_kb.add_content.assert_awaited_once_with(s3_key="s3://bucket/one.pdf", force_reprocess=True)
    save_results.assert_awaited_once()
    mark_completed.assert_not_awaited()
    mark_failed.assert_not_awaited()
