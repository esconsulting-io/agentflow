from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.batch import job_store, processor
from framework.batch.background_follow_up import background_result_extra_metadata
from framework.batch.job_store import _recovered_background_result
from framework.batch.processor import (
    _consume_background_runner_events,
    _execute_background_job,
    _is_cancelled_result,
    process_sub_agent_job,
    process_tool_job,
)
from framework.models.executable import Event, EventMetadata
from framework.services.execution_contract import TERMINAL_OUTCOME_INCOMPLETE, TERMINAL_OUTCOME_USER_STOPPED
from framework.tools.runtime_context import ToolRuntimeSnapshot


class _NeverRunTool:
    def __init__(self) -> None:
        self.called = False

    async def run(self, **_kwargs):  # type: ignore[override]
        self.called = True
        yield None


class _LongRunningExecutable:
    def __init__(self) -> None:
        self.kwargs = None

    async def run(self, **kwargs):  # type: ignore[override]
        self.kwargs = kwargs
        await asyncio.sleep(3600)
        if False:
            yield None


class _SchedulerCancelledExecutable:
    async def run(self, **_kwargs):  # type: ignore[override]
        if False:
            yield None
        raise asyncio.CancelledError


class _SaveResultsScalar:
    def scalar(self) -> int:
        return 1


class _SaveResultsSession:
    def __init__(self) -> None:
        self.calls = []
        self.committed = False
        self.rolled_back = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return None

    async def execute(self, stmt, params):  # noqa: ANN001
        self.calls.append((str(stmt), params))
        if "SELECT COUNT(*) AS processed_count" in str(stmt):
            return _SaveResultsScalar()
        return SimpleNamespace()

    async def commit(self):
        self.committed = True

    async def rollback(self):
        self.rolled_back = True


class _SaveResultsDatabase:
    def __init__(self, session: _SaveResultsSession) -> None:
        self._session = session

    def async_session_factory(self) -> _SaveResultsSession:
        return self._session


async def _run_mock_background_job(
    monkeypatch: pytest.MonkeyPatch,
    *,
    role: str,
    result: object,
) -> tuple[AsyncMock, dict]:
    save_results = AsyncMock()
    finalized: list[dict] = []

    async def _finalize_background_job(**kwargs):
        finalized.append(kwargs)

    monkeypatch.setattr(processor, "mark_processing", AsyncMock(return_value=True))
    monkeypatch.setattr(processor.ExecutionService, "update_execution_part_status", AsyncMock())
    monkeypatch.setattr(
        processor,
        "_await_background_runner_result",
        AsyncMock(return_value=(result, "completed")),
    )
    monkeypatch.setattr(processor, "save_results", save_results)
    monkeypatch.setattr(processor, "_finalize_background_job", _finalize_background_job)
    monkeypatch.setattr(processor, "deregister_call", AsyncMock())

    await _execute_background_job(
        job_id="job_artifact_result",
        runner=object(),
        conversation_id="conv_1",
        root_call_id="root_1",
        role=role,
        tool_call_id="call_artifact_result",
        tool_name="artifact_producer",
        cancellation_token=asyncio.Event(),
        timeout_seconds=30,
    )
    return save_results, finalized[0]


@pytest.mark.asyncio
async def test_process_tool_job_skips_when_job_not_queued():
    tool = _NeverRunTool()
    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=False)),
        patch("framework.batch.processor.save_results", new=AsyncMock()) as save_results,
        patch("framework.batch.processor.mark_completed", new=AsyncMock()) as mark_completed,
        patch("framework.batch.processor.mark_failed", new=AsyncMock()) as mark_failed,
        patch("framework.batch.processor.ExecutionService.complete_execution_part", new=AsyncMock()) as complete_part,
    ):
        await process_tool_job(
            job_id="tool_job_skip",
            tool_obj=tool,
            raw_args="{}",
            tool_call_id="tool_call_1",
            tool_name="test_tool",
            conversation_id=None,
            message_id=None,
            parent_call_id="parent_1",
            root_call_id="root_1",
            runtime_snapshot=ToolRuntimeSnapshot(),
        )

    assert tool.called is False
    save_results.assert_not_awaited()
    mark_completed.assert_not_awaited()
    mark_failed.assert_not_awaited()
    complete_part.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_background_job_preserves_failed_runner_payload_through_real_save_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failed_payload = {
        "error_message": "tool exploded",
        "error_type": "ToolExecutionError",
        "terminal_outcome": TERMINAL_OUTCOME_INCOMPLETE,
    }
    finalized: list[dict] = []
    session = _SaveResultsSession()

    async def _finalize_background_job(**kwargs):
        finalized.append(kwargs)

    monkeypatch.setattr(processor, "mark_processing", AsyncMock(return_value=True))
    monkeypatch.setattr(processor.ExecutionService, "update_execution_part_status", AsyncMock())
    monkeypatch.setattr(
        processor, "_await_background_runner_result", AsyncMock(return_value=(failed_payload, "failed"))
    )
    monkeypatch.setattr(processor, "_finalize_background_job", _finalize_background_job)
    monkeypatch.setattr(processor, "deregister_call", AsyncMock())
    monkeypatch.setattr(job_store, "get_database", AsyncMock(return_value=_SaveResultsDatabase(session)))

    await _execute_background_job(
        job_id="job_failed_runner",
        runner=object(),
        conversation_id="conv_1",
        root_call_id="root_1",
        role="tool",
        tool_call_id="tool_call_failed",
        tool_name="test_tool",
        cancellation_token=asyncio.Event(),
        timeout_seconds=30,
    )

    assert session.committed is True
    assert session.rolled_back is False
    assert finalized[0]["background_result"] is failed_payload
    assert finalized[0]["terminal_status"] == "failed"
    assert finalized[0]["success"] is False


@pytest.mark.asyncio
async def test_execute_background_sub_agent_passes_selected_artifact_ids_to_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = (
        '<artifact-marker type="html_canvas" id="art_canvas_1" '
        'stream_status="complete" has_renderable_payload="true" />'
    )
    save_results, finalized = await _run_mock_background_job(
        monkeypatch,
        role="sub-agent",
        result=f"Canvas ready. {marker}",
    )

    parent_result = {
        "artifact_ids": ["art_canvas_1"],
        "result": "Canvas ready. ",
    }
    save_results.assert_awaited_once_with(
        "job_artifact_result",
        [{"index": 0, "success": True, "result": parent_result, "error": None}],
    )
    assert finalized["background_result"] == parent_result
    assert finalized["success"] is True


@pytest.mark.asyncio
async def test_execute_background_job_rejects_malformed_artifact_ids_before_persistence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    save_results, finalized = await _run_mock_background_job(
        monkeypatch,
        role="tool",
        result={"artifact_ids": ["not_an_artifact"]},
    )

    saved_result = save_results.await_args.args[1][0]
    assert saved_result["success"] is False
    assert saved_result["result"] is None
    assert "artifact_ids must be a list of canonical art_ IDs" in saved_result["error"]
    assert finalized["background_result"]["error_type"] == "ToolResultContractError"
    assert finalized["terminal_status"] == "failed"
    assert finalized["success"] is False


@pytest.mark.asyncio
async def test_process_sub_agent_job_skips_when_job_not_queued():
    sub_agent = _NeverRunTool()
    with (
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=False)),
        patch("framework.batch.processor.save_results", new=AsyncMock()) as save_results,
        patch("framework.batch.processor.mark_completed", new=AsyncMock()) as mark_completed,
        patch("framework.batch.processor.mark_failed", new=AsyncMock()) as mark_failed,
        patch("framework.batch.processor.ExecutionService.complete_execution_part", new=AsyncMock()) as complete_part,
    ):
        await process_sub_agent_job(
            job_id="sub_agent_job_skip",
            sub_agent=sub_agent,
            raw_args="{}",
            tool_call_id="sub_call_1",
            tool_name="test_sub_agent",
            conversation_id=None,
            message_id=None,
            parent_call_id="parent_1",
            root_call_id="root_1",
            scoped_history=[],
            depth=1,
            request_context=None,
        )

    assert sub_agent.called is False
    save_results.assert_not_awaited()
    mark_completed.assert_not_awaited()
    mark_failed.assert_not_awaited()
    complete_part.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_sub_agent_job_cleans_up_registration_when_model_is_invalid():
    sub_agent = _NeverRunTool()
    cancellation_token = asyncio.Event()

    with (
        patch(
            "framework.batch.processor.register_call", new=AsyncMock(return_value=cancellation_token)
        ) as register_mock,
        patch("framework.batch.processor.deregister_call", new=AsyncMock()) as deregister_mock,
        pytest.raises(ValueError, match="Unsupported background sub-agent model override"),
    ):
        await process_sub_agent_job(
            job_id="sub_agent_job_invalid_model",
            sub_agent=sub_agent,
            raw_args="{}",
            tool_call_id="sub_call_invalid_model",
            tool_name="test_sub_agent",
            conversation_id=None,
            message_id=None,
            parent_call_id="parent_1",
            root_call_id="root_1",
            scoped_history=[],
            depth=1,
            model="not-a-supported-model",
            request_context=None,
        )

    register_mock.assert_awaited_once_with("sub_call_invalid_model")
    deregister_mock.assert_awaited_once_with("sub_call_invalid_model")
    assert sub_agent.called is False


def test_is_cancelled_result_detects_operation_cancelled_payload():
    assert _is_cancelled_result({"error_type": "OperationCancelled"}) is True
    assert _is_cancelled_result({"cancelled": True}) is True
    assert _is_cancelled_result({"terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED}) is True
    assert _is_cancelled_result({"error_type": "OtherError"}) is False
    assert _is_cancelled_result({"error_type": None}) is False
    assert _is_cancelled_result("not-a-dict") is False


def test_background_result_extra_metadata_lifts_contract_terminal_outcome():
    assert background_result_extra_metadata({"terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED}) == {
        "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED
    }


@pytest.mark.parametrize(
    "result",
    [
        {"terminal_outcome": "not_a_contract_value"},
        {"terminal_outcome": 7},
        {"ok": True},
        "not-a-dict",
    ],
)
def test_background_result_extra_metadata_ignores_non_contract_values(result):
    assert background_result_extra_metadata(result) is None


def test_recovered_background_result_keeps_cancelled_payload_canonical():
    result = {"cancelled": True, "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED}

    recovered = _recovered_background_result("cancelled", [SimpleNamespace(result=result, error=None)], None)

    assert recovered == result


def test_recovered_background_result_synthesizes_cancelled_payload_without_item_result():
    recovered = _recovered_background_result(
        "cancelled",
        [SimpleNamespace(result=None, error="Operation cancelled by user request")],
        "Operation cancelled by user request",
    )

    assert recovered == {"cancelled": True, "status": "cancelled", "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED}


@pytest.mark.asyncio
async def test_consume_background_runner_events_uses_terminal_metadata_status():
    async def _runner():
        yield Event.end(
            call_id="tool_call_1",
            root_call_id="root_1",
            result={"terminal_outcome": TERMINAL_OUTCOME_INCOMPLETE},
            metadata=EventMetadata(content_type="json").with_terminal_outcome(
                TERMINAL_OUTCOME_INCOMPLETE,
                execution_status="failed",
            ),
            seq=1,
        )

    result, status = await _consume_background_runner_events(
        runner=_runner(),
        conversation_id=None,
        root_call_id="root_1",
        job_id="job_1",
        role="tool",
        tool_call_id="tool_call_1",
    )

    assert result == {"terminal_outcome": TERMINAL_OUTCOME_INCOMPLETE}
    assert status == "failed"


@pytest.mark.asyncio
async def test_process_tool_job_cancels_running_job_when_token_is_set():
    tool = _LongRunningExecutable()
    cancellation_token = asyncio.Event()
    cancellation_token.set()

    with (
        patch(
            "framework.batch.processor.register_call", new=AsyncMock(return_value=cancellation_token)
        ) as register_mock,
        patch("framework.batch.processor.deregister_call", new=AsyncMock()) as deregister_mock,
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.save_results", new=AsyncMock()) as save_results,
        patch("framework.batch.processor.mark_cancelled", new=AsyncMock(return_value=True)) as mark_cancelled,
        patch("framework.batch.processor.mark_completed", new=AsyncMock()) as mark_completed,
        patch("framework.batch.processor.mark_failed", new=AsyncMock()) as mark_failed,
        patch("framework.batch.processor.ExecutionService.update_execution_part_status", new=AsyncMock()),
    ):
        await process_tool_job(
            job_id="tool_job_cancelled",
            tool_obj=tool,
            raw_args="{}",
            tool_call_id="tool_call_cancel",
            tool_name="test_tool",
            conversation_id=None,
            message_id=None,
            parent_call_id="parent_1",
            root_call_id="root_1",
            runtime_snapshot=ToolRuntimeSnapshot(),
        )

    register_mock.assert_awaited_once_with("tool_call_cancel")
    deregister_mock.assert_awaited_once_with("tool_call_cancel")
    assert tool.kwargs is not None
    assert tool.kwargs["cancellation_token"] is cancellation_token
    mark_cancelled.assert_awaited_once_with("tool_job_cancelled", "Operation cancelled by user request")
    mark_completed.assert_not_awaited()
    mark_failed.assert_not_awaited()
    saved_record = save_results.await_args.args[1][0]
    assert saved_record["status"] == "cancelled"
    assert saved_record["result"] == {
        "cancelled": True,
        "status": "cancelled",
        "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED,
    }


@pytest.mark.asyncio
async def test_process_sub_agent_job_cancels_running_job_when_token_is_set():
    sub_agent = _LongRunningExecutable()
    cancellation_token = asyncio.Event()
    cancellation_token.set()

    with (
        patch(
            "framework.batch.processor.register_call", new=AsyncMock(return_value=cancellation_token)
        ) as register_mock,
        patch("framework.batch.processor.deregister_call", new=AsyncMock()) as deregister_mock,
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.save_results", new=AsyncMock()) as save_results,
        patch("framework.batch.processor.mark_cancelled", new=AsyncMock(return_value=True)) as mark_cancelled,
        patch("framework.batch.processor.mark_completed", new=AsyncMock()) as mark_completed,
        patch("framework.batch.processor.mark_failed", new=AsyncMock()) as mark_failed,
        patch("framework.batch.processor.ExecutionService.update_execution_part_status", new=AsyncMock()),
    ):
        await process_sub_agent_job(
            job_id="sub_agent_job_cancelled",
            sub_agent=sub_agent,
            raw_args="{}",
            tool_call_id="sub_call_cancel",
            tool_name="test_sub_agent",
            conversation_id=None,
            message_id=None,
            parent_call_id="parent_1",
            root_call_id="root_1",
            scoped_history=[],
            depth=1,
            request_context=None,
        )

    register_mock.assert_awaited_once_with("sub_call_cancel")
    deregister_mock.assert_awaited_once_with("sub_call_cancel")
    assert sub_agent.kwargs is not None
    assert sub_agent.kwargs["cancellation_token"] is cancellation_token
    mark_cancelled.assert_awaited_once_with("sub_agent_job_cancelled", "Operation cancelled by user request")
    mark_completed.assert_not_awaited()
    mark_failed.assert_not_awaited()
    saved_record = save_results.await_args.args[1][0]
    assert saved_record["status"] == "cancelled"
    assert saved_record["result"] == {
        "cancelled": True,
        "status": "cancelled",
        "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED,
    }


@pytest.mark.asyncio
async def test_process_tool_job_leaves_scheduler_cancelled_job_recoverable():
    with (
        patch("framework.batch.processor.register_call", new=AsyncMock(return_value=asyncio.Event())),
        patch("framework.batch.processor.deregister_call", new=AsyncMock()) as deregister_mock,
        patch("framework.batch.processor.mark_processing", new=AsyncMock(return_value=True)),
        patch("framework.batch.processor.save_results", new=AsyncMock()) as save_results,
        patch("framework.batch.processor.mark_cancelled", new=AsyncMock()) as mark_cancelled,
        patch("framework.batch.processor.mark_completed", new=AsyncMock()) as mark_completed,
        patch("framework.batch.processor.mark_failed", new=AsyncMock()) as mark_failed,
        patch("framework.batch.processor.ExecutionService.update_execution_part_status", new=AsyncMock()),
        pytest.raises(asyncio.CancelledError),
    ):
        await process_tool_job(
            job_id="tool_job_scheduler_cancelled",
            tool_obj=_SchedulerCancelledExecutable(),
            raw_args="{}",
            tool_call_id="tool_call_scheduler_cancelled",
            tool_name="test_tool",
            conversation_id=None,
            message_id=None,
            parent_call_id="parent_1",
            root_call_id="root_1",
            runtime_snapshot=ToolRuntimeSnapshot(),
        )

    save_results.assert_not_awaited()
    mark_cancelled.assert_not_awaited()
    mark_completed.assert_not_awaited()
    mark_failed.assert_not_awaited()
    deregister_mock.assert_awaited_once_with("tool_call_scheduler_cancelled")
