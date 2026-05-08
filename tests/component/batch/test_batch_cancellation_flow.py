from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from framework.batch.processor import (
    _is_cancelled_result,
    process_sub_agent_job,
    process_tool_job,
)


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
            request_context=None,
        )

    assert tool.called is False
    save_results.assert_not_awaited()
    mark_completed.assert_not_awaited()
    mark_failed.assert_not_awaited()
    complete_part.assert_not_awaited()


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
            request_context=None,
        )

    assert sub_agent.called is False
    save_results.assert_not_awaited()
    mark_completed.assert_not_awaited()
    mark_failed.assert_not_awaited()
    complete_part.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_tool_job_cleans_up_registration_when_model_is_invalid():
    tool = _NeverRunTool()
    cancellation_token = asyncio.Event()

    with (
        patch(
            "framework.batch.processor.register_call", new=AsyncMock(return_value=cancellation_token)
        ) as register_mock,
        patch("framework.batch.processor.deregister_call", new=AsyncMock()) as deregister_mock,
        pytest.raises(ValueError, match="Unsupported background tool model override"),
    ):
        await process_tool_job(
            job_id="tool_job_invalid_model",
            tool_obj=tool,
            raw_args="{}",
            tool_call_id="tool_call_invalid_model",
            tool_name="test_tool",
            conversation_id=None,
            message_id=None,
            parent_call_id="parent_1",
            root_call_id="root_1",
            model="not-a-supported-model",
            request_context=None,
        )

    register_mock.assert_awaited_once_with("tool_call_invalid_model")
    deregister_mock.assert_awaited_once_with("tool_call_invalid_model")
    assert tool.called is False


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
            model="not-a-supported-model",
            request_context=None,
        )

    register_mock.assert_awaited_once_with("sub_call_invalid_model")
    deregister_mock.assert_awaited_once_with("sub_call_invalid_model")
    assert sub_agent.called is False


def test_is_cancelled_result_detects_operation_cancelled_payload():
    assert _is_cancelled_result({"error_type": "OperationCancelled"}) is True
    assert _is_cancelled_result({"error_type": "OtherError"}) is False
    assert _is_cancelled_result({"error_type": None}) is False
    assert _is_cancelled_result("not-a-dict") is False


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
            request_context=None,
        )

    register_mock.assert_awaited_once_with("tool_call_cancel")
    deregister_mock.assert_awaited_once_with("tool_call_cancel")
    assert tool.kwargs is not None
    assert tool.kwargs["cancellation_token"] is cancellation_token
    mark_cancelled.assert_awaited_once_with("tool_job_cancelled", "Operation cancelled by user request")
    mark_completed.assert_not_awaited()
    mark_failed.assert_not_awaited()
    saved_result = save_results.await_args.args[1][0]["result"]
    assert saved_result["error_type"] == "OperationCancelled"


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
            request_context=None,
        )

    register_mock.assert_awaited_once_with("sub_call_cancel")
    deregister_mock.assert_awaited_once_with("sub_call_cancel")
    assert sub_agent.kwargs is not None
    assert sub_agent.kwargs["cancellation_token"] is cancellation_token
    mark_cancelled.assert_awaited_once_with("sub_agent_job_cancelled", "Operation cancelled by user request")
    mark_completed.assert_not_awaited()
    mark_failed.assert_not_awaited()
    saved_result = save_results.await_args.args[1][0]["result"]
    assert saved_result["error_type"] == "OperationCancelled"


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
            request_context=None,
        )

    save_results.assert_not_awaited()
    mark_cancelled.assert_not_awaited()
    mark_completed.assert_not_awaited()
    mark_failed.assert_not_awaited()
    deregister_mock.assert_awaited_once_with("tool_call_scheduler_cancelled")
