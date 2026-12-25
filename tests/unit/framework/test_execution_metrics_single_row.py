"""One metrics row per call, on every terminal outcome.

A failed root agent run used to persist two ``execution_metrics`` rows for the
same ``call_id``: the agent's own fire-and-forget write from ``_do``'s
``finally``, plus a second insert from ``Executable.run`` carrying the terminal
error. The two raced, so neither row was reliably the complete one, and any
aggregate over ``duration_ms`` double-counted every failure.

``run()`` now invokes a finalizer the body published, exactly once, with the
terminal outcome — so the error lands on the same row as the latency stages.
"""

from __future__ import annotations

import pytest

from agentflow_core.execution.executable import Executable
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.utils.async_tasks import drain_background_tasks


class _RecordingExecutable(Executable):
    """Publishes a finalizer the way ``Agent._do`` does, and records every call."""

    _role = ExecutionType.AGENT

    def __init__(self, *, fail: bool, enable_metrics: bool = True) -> None:
        super().__init__(name="recorder", enable_metrics=enable_metrics)
        self._fail = fail
        self.finalize_calls: list[dict] = []

    async def _finalize(self, *, success: bool, error_type: str | None, error_message: str | None) -> None:
        self.finalize_calls.append({"success": success, "error_type": error_type, "error_message": error_message})

    async def _do(self, input, context: ExecutionContext, **kwargs):  # noqa: A002 — base signature
        try:
            if self._fail:
                raise RuntimeError("boom")
            return
            yield  # pragma: no cover — makes ``_do`` an async generator
        finally:
            context.finalize_execution_metrics = self._finalize


class _EarlyFailureExecutable(Executable):
    _role = ExecutionType.AGENT

    async def _do(self, input, context: ExecutionContext, **kwargs):  # noqa: A002, ARG002
        raise RuntimeError("prepare failed")
        yield  # pragma: no cover


async def _drive(runner: _RecordingExecutable) -> None:
    try:
        async for _ in runner.run(input="hi", conversation_id="conv_1"):
            pass
    except Exception:  # noqa: BLE001 — the failing case surfaces its error here
        pass
    await drain_background_tasks()


@pytest.mark.asyncio
async def test_successful_run_finalizes_metrics_exactly_once():
    runner = _RecordingExecutable(fail=False)

    await _drive(runner)

    assert len(runner.finalize_calls) == 1
    assert runner.finalize_calls[0]["success"] is True
    assert runner.finalize_calls[0]["error_type"] is None


@pytest.mark.asyncio
async def test_failed_run_finalizes_once_and_carries_the_error():
    """The regression: this used to be two writes, one of them error-less."""
    runner = _RecordingExecutable(fail=True)

    await _drive(runner)

    assert len(runner.finalize_calls) == 1
    call = runner.finalize_calls[0]
    assert call["success"] is False
    # The error must ride the same row as the latency stages, not a second one.
    assert call["error_type"] == "RuntimeError"
    assert call["error_message"]


@pytest.mark.asyncio
async def test_run_does_not_wait_for_the_metrics_write():
    """The user has their answer; the run must not hold the SSE connection
    open for a DB round-trip. If run() awaited the finalizer, this deadlocks."""
    import asyncio

    release = asyncio.Event()
    started = asyncio.Event()
    finished = asyncio.Event()

    class _BlockingExecutable(Executable):
        _role = ExecutionType.AGENT

        async def _finalize(self, *, success, error_type, error_message):  # noqa: ARG002
            started.set()
            await release.wait()
            finished.set()

        async def _do(self, input, context, **kwargs):  # noqa: A002 — base signature
            try:
                return
                yield  # pragma: no cover — makes ``_do`` an async generator
            finally:
                context.finalize_execution_metrics = self._finalize

    runner = _BlockingExecutable(name="blocking")

    async for _ in runner.run(input="hi", conversation_id="conv_1"):
        pass

    # run() completed while the write is still blocked mid-flight.
    assert not finished.is_set()
    await asyncio.wait_for(started.wait(), timeout=1.0)

    # And the write is a tracked task the shutdown drain completes, not a leak.
    release.set()
    await drain_background_tasks(timeout=2.0)
    assert finished.is_set()


@pytest.mark.asyncio
async def test_finalizer_is_cleared_so_a_reused_context_cannot_double_write():
    runner = _RecordingExecutable(fail=False)
    await _drive(runner)

    assert len(runner.finalize_calls) == 1
    # A second drain must not replay the finalizer.
    await drain_background_tasks()
    assert len(runner.finalize_calls) == 1


@pytest.mark.asyncio
async def test_disabled_metrics_clear_but_do_not_fire_a_published_finalizer():
    runner = _RecordingExecutable(fail=False, enable_metrics=False)

    await _drive(runner)

    assert runner.finalize_calls == []


@pytest.mark.asyncio
async def test_early_agent_failure_without_body_finalizer_still_persists_one_row(monkeypatch):
    """Preparation failures happen before Agent._do can publish its finalizer."""
    writes = []

    async def capture_log_execution_metrics(**kwargs):
        writes.append(kwargs)

    monkeypatch.setattr(
        "agentflow_core.execution.recording.ExecutionService.log_execution_metrics",
        capture_log_execution_metrics,
    )

    runner = _EarlyFailureExecutable(name="early-failure")
    await _drive(runner)

    assert len(writes) == 1
    metrics = writes[0]["metrics"]
    assert metrics.success is False
    assert metrics.error_type == "RuntimeError"
    assert metrics.error_message == "prepare failed"
    assert metrics.custom_metrics["primary_model"] == "unknown"


@pytest.mark.asyncio
async def test_early_agent_failure_respects_disabled_metrics(monkeypatch):
    writes = []

    async def capture_log_execution_metrics(**kwargs):
        writes.append(kwargs)

    monkeypatch.setattr(
        "agentflow_core.execution.recording.ExecutionService.log_execution_metrics",
        capture_log_execution_metrics,
    )

    runner = _EarlyFailureExecutable(name="early-failure-disabled", enable_metrics=False)
    await _drive(runner)

    assert writes == []
