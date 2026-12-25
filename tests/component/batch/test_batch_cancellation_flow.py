from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic import BaseModel
import pytest

from agentflow_core.batch.background_follow_up import is_cancelled_background_result
from agentflow_core.database.job_control.job_recovery import _recovered_background_result
from agentflow_core.execution_contract import TERMINAL_OUTCOME_INCOMPLETE, TERMINAL_OUTCOME_USER_STOPPED
from agentflow_core.job_control.background_result import background_result_extra_metadata
from agentflow_core.models.executable import Event, EventMetadata
from agentflow_core.tools.runtime_context import ToolRuntimeSnapshot
from agentflow_core.workers import background_execution as processor
from agentflow_core.workers.background_execution import (
    _consume_background_runner_events,
    _execute_background_job,
    process_sub_agent_job,
    process_tool_job,
)
from tests.fixtures.batch_jobs import make_batch_job_ownership


class _NeverRunTool:
    control_field_names = frozenset()
    args_schema = BaseModel

    def __init__(self) -> None:
        self.called = False

    async def run(self, **_kwargs):  # type: ignore[override]
        self.called = True
        yield None

    execute_as_tool = run


class _LongRunningExecutable:
    control_field_names = frozenset()
    args_schema = BaseModel

    def __init__(self) -> None:
        self.kwargs = None

    async def run(self, **kwargs):  # type: ignore[override]
        self.kwargs = kwargs
        await asyncio.Event().wait()
        if False:
            yield None

    execute_as_tool = run


class _SchedulerCancelledExecutable:
    async def run(self, **_kwargs):  # type: ignore[override]
        if False:
            yield None
        raise asyncio.CancelledError


async def _run_mock_background_job(
    monkeypatch: pytest.MonkeyPatch,
    *,
    role: str,
    result: object,
) -> tuple[AsyncMock, dict]:
    save_results = AsyncMock()
    finalized: list[dict] = []

    async def finalize_background_job(**kwargs):
        finalized.append(kwargs)

    monkeypatch.setattr(processor, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(processor.ExecutionService, "begin_queued_execution_part", AsyncMock())
    monkeypatch.setattr(
        processor,
        "await_background_runner_result",
        AsyncMock(return_value=(result, "completed", {})),
    )
    monkeypatch.setattr(processor, "save_results", save_results)
    monkeypatch.setattr(processor, "finalize_background_job", finalize_background_job)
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


async def test_process_tool_job_skips_when_job_not_queued():
    tool = _NeverRunTool()
    with (
        patch("agentflow_core.workers.background_execution.mark_processing", new=AsyncMock(return_value=None)),
        patch("agentflow_core.workers.background_execution.save_results", new=AsyncMock()) as save_results,
        patch("agentflow_core.workers.background_execution.mark_completed", new=AsyncMock()) as mark_completed,
        patch("agentflow_core.workers.background_execution.mark_failed", new=AsyncMock()) as mark_failed,
        patch(
            "agentflow_core.workers.background_execution.ExecutionService.complete_execution_part", new=AsyncMock()
        ) as complete_part,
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
            runtime_snapshot=ToolRuntimeSnapshot(memory_enabled=True, memory_policy=None),
        )

    assert tool.called is False
    save_results.assert_not_awaited()
    mark_completed.assert_not_awaited()
    mark_failed.assert_not_awaited()
    complete_part.assert_not_awaited()


async def test_execute_background_job_publishes_failed_runner_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failed_payload = {
        "error_message": "tool exploded",
        "error_type": "ToolExecutionError",
        "terminal_outcome": TERMINAL_OUTCOME_INCOMPLETE,
    }
    finalized: list[dict] = []
    save_results = AsyncMock()

    async def finalize_background_job(**kwargs):
        finalized.append(kwargs)

    monkeypatch.setattr(processor, "mark_processing", AsyncMock(side_effect=make_batch_job_ownership))
    monkeypatch.setattr(processor.ExecutionService, "begin_queued_execution_part", AsyncMock())
    monkeypatch.setattr(
        processor, "await_background_runner_result", AsyncMock(return_value=(failed_payload, "failed", {}))
    )
    monkeypatch.setattr(processor, "finalize_background_job", finalize_background_job)
    monkeypatch.setattr(processor, "deregister_call", AsyncMock())
    monkeypatch.setattr(processor, "save_results", save_results)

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

    save_results.assert_awaited_once_with(
        make_batch_job_ownership("job_failed_runner"),
        [
            {
                "index": 0,
                "success": False,
                "result": failed_payload,
                "error": str(failed_payload),
            }
        ],
    )
    assert finalized[0]["background_result"] is failed_payload
    assert finalized[0]["terminal_status"] == "failed"
    assert finalized[0]["success"] is False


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
        make_batch_job_ownership("job_artifact_result"),
        [{"index": 0, "success": True, "result": parent_result, "error": None}],
    )
    assert finalized["background_result"] == parent_result
    assert finalized["success"] is True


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
    assert saved_result["result"] == {
        "error_type": "ToolResultContractError",
        "error_message": "artifact_ids must be a list of canonical art_ IDs",
    }
    assert saved_result["error"] == "artifact_ids must be a list of canonical art_ IDs"
    assert finalized["background_result"]["error_type"] == "ToolResultContractError"
    assert finalized["terminal_status"] == "failed"
    assert finalized["success"] is False


async def test_process_sub_agent_job_skips_when_job_not_queued():
    sub_agent = _NeverRunTool()
    with (
        patch("agentflow_core.workers.background_execution.mark_processing", new=AsyncMock(return_value=None)),
        patch("agentflow_core.workers.background_execution.save_results", new=AsyncMock()) as save_results,
        patch("agentflow_core.workers.background_execution.mark_completed", new=AsyncMock()) as mark_completed,
        patch("agentflow_core.workers.background_execution.mark_failed", new=AsyncMock()) as mark_failed,
        patch(
            "agentflow_core.workers.background_execution.ExecutionService.complete_execution_part", new=AsyncMock()
        ) as complete_part,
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


async def test_process_sub_agent_job_cleans_up_registration_when_trace_flag_is_invalid():
    sub_agent = _NeverRunTool()
    cancellation_token = asyncio.Event()

    with (
        patch(
            "agentflow_core.workers.background_execution.register_call", new=AsyncMock(return_value=cancellation_token)
        ) as register_mock,
        patch("agentflow_core.workers.background_execution.deregister_call", new=AsyncMock()) as deregister_mock,
        pytest.raises(ValueError, match="persist_trace_phases must be a boolean"),
    ):
        await process_sub_agent_job(
            job_id="sub_agent_job_invalid_model",
            persist_trace_phases="invalid",  # type: ignore[arg-type]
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
            request_context=None,
        )

    register_mock.assert_awaited_once_with("sub_agent_job_invalid_model", require_distributed=True)
    deregister_mock.assert_awaited_once_with("sub_agent_job_invalid_model")
    assert sub_agent.called is False


def test_is_cancelled_background_result_detects_operation_cancelled_payload():
    assert is_cancelled_background_result({"error_type": "OperationCancelled"}) is True
    assert is_cancelled_background_result({"cancelled": True}) is True
    assert is_cancelled_background_result({"terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED}) is True
    assert is_cancelled_background_result({"error_type": "OtherError"}) is False
    assert is_cancelled_background_result({"error_type": None}) is False
    assert is_cancelled_background_result("not-a-dict") is False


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

    result, status, _run_metadata = await _consume_background_runner_events(
        runner=_runner(),
        conversation_id=None,
        root_call_id="root_1",
        job_id="job_1",
        role="tool",
        tool_call_id="tool_call_1",
    )

    assert result == {"terminal_outcome": TERMINAL_OUTCOME_INCOMPLETE}
    assert status == "failed"


async def test_process_tool_job_cancels_running_job_when_token_is_set():
    tool = _LongRunningExecutable()
    cancellation_token = asyncio.Event()
    cancellation_token.set()

    with (
        patch(
            "agentflow_core.workers.background_execution.register_call", new=AsyncMock(return_value=cancellation_token)
        ) as register_mock,
        patch("agentflow_core.workers.background_execution.deregister_call", new=AsyncMock()) as deregister_mock,
        patch(
            "agentflow_core.workers.background_execution.mark_processing",
            new=AsyncMock(side_effect=make_batch_job_ownership),
        ),
        patch("agentflow_core.workers.background_execution.save_results", new=AsyncMock()) as save_results,
        patch(
            "agentflow_core.workers.background_execution.mark_cancelled", new=AsyncMock(return_value=True)
        ) as mark_cancelled,
        patch("agentflow_core.workers.background_execution.mark_completed", new=AsyncMock()) as mark_completed,
        patch("agentflow_core.workers.background_execution.mark_failed", new=AsyncMock()) as mark_failed,
        patch(
            "agentflow_core.workers.background_execution.ExecutionService.begin_queued_execution_part", new=AsyncMock()
        ),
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
            runtime_snapshot=ToolRuntimeSnapshot(memory_enabled=True, memory_policy=None),
        )

    register_mock.assert_awaited_once_with("tool_job_cancelled", require_distributed=True)
    deregister_mock.assert_awaited_once_with("tool_job_cancelled")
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


async def test_process_sub_agent_job_cancels_running_job_when_token_is_set():
    sub_agent = _LongRunningExecutable()
    cancellation_token = asyncio.Event()
    cancellation_token.set()

    with (
        patch(
            "agentflow_core.workers.background_execution.register_call", new=AsyncMock(return_value=cancellation_token)
        ) as register_mock,
        patch("agentflow_core.workers.background_execution.deregister_call", new=AsyncMock()) as deregister_mock,
        patch(
            "agentflow_core.workers.background_execution.mark_processing",
            new=AsyncMock(side_effect=make_batch_job_ownership),
        ),
        patch("agentflow_core.workers.background_execution.save_results", new=AsyncMock()) as save_results,
        patch(
            "agentflow_core.workers.background_execution.mark_cancelled", new=AsyncMock(return_value=True)
        ) as mark_cancelled,
        patch("agentflow_core.workers.background_execution.mark_completed", new=AsyncMock()) as mark_completed,
        patch("agentflow_core.workers.background_execution.mark_failed", new=AsyncMock()) as mark_failed,
        patch(
            "agentflow_core.workers.background_execution.ExecutionService.begin_queued_execution_part", new=AsyncMock()
        ),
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

    register_mock.assert_awaited_once_with("sub_agent_job_cancelled", require_distributed=True)
    deregister_mock.assert_awaited_once_with("sub_agent_job_cancelled")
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


async def test_process_tool_job_leaves_scheduler_cancelled_job_recoverable():
    with (
        patch("agentflow_core.workers.background_execution.register_call", new=AsyncMock(return_value=asyncio.Event())),
        patch("agentflow_core.workers.background_execution.deregister_call", new=AsyncMock()) as deregister_mock,
        patch(
            "agentflow_core.workers.background_execution.mark_processing",
            new=AsyncMock(side_effect=make_batch_job_ownership),
        ),
        patch("agentflow_core.workers.background_execution.save_results", new=AsyncMock()) as save_results,
        patch("agentflow_core.workers.background_execution.mark_cancelled", new=AsyncMock()) as mark_cancelled,
        patch("agentflow_core.workers.background_execution.mark_completed", new=AsyncMock()) as mark_completed,
        patch("agentflow_core.workers.background_execution.mark_failed", new=AsyncMock()) as mark_failed,
        patch(
            "agentflow_core.workers.background_execution.ExecutionService.begin_queued_execution_part", new=AsyncMock()
        ),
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
            runtime_snapshot=ToolRuntimeSnapshot(memory_enabled=True, memory_policy=None),
        )

    save_results.assert_not_awaited()
    mark_cancelled.assert_not_awaited()
    mark_completed.assert_not_awaited()
    mark_failed.assert_not_awaited()
    deregister_mock.assert_awaited_once_with("tool_job_scheduler_cancelled")
