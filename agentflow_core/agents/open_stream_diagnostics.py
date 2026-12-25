"""Live diagnostics while an LLM stream opens, and cleanup of an open the agent abandoned."""

import asyncio
from collections.abc import AsyncIterator
import contextlib
from typing import Any

from agentflow_core.llm.litellm_service import DiagnosticPhaseChannel


async def _stream_live_open_diagnostics(
    *,
    channel: DiagnosticPhaseChannel,
    open_task: "asyncio.Task[Any]",
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """Yield open-window diagnostic phase events as the LLM client records them.

    Selects between the diagnostic channel and the pending open task and returns
    transitions as they arrive. The caller turns them into trace events so it can
    assign sequence numbers after any phase that precedes the live span.
    """
    transition_task: asyncio.Task[tuple[str, dict[str, Any]]] | None = None
    try:
        while not open_task.done():
            transition_task = asyncio.ensure_future(channel.next_transition())
            try:
                done, _pending = await asyncio.wait(
                    {transition_task, open_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if transition_task not in done:
                    continue
                transition = transition_task.result()
            finally:
                if transition_task is not None:
                    if not transition_task.done():
                        transition_task.cancel()
                    with contextlib.suppress(BaseException):
                        await transition_task
                    transition_task = None
            yield transition
        for transition in channel.drain_pending():
            yield transition
    finally:
        if transition_task is not None:
            if not transition_task.done():
                transition_task.cancel()
            with contextlib.suppress(BaseException):
                await transition_task


async def _discard_orphaned_open_stream(open_task: "asyncio.Task[Any]") -> None:
    """Cancel a still-pending open task and close any stream it already produced.

    If the agent generator is torn down while diagnostics are draining, the open
    may have already handed back a stream that owns an LLM concurrency slot; close
    it so the slot is released (``aclose`` is idempotent).
    """
    if not open_task.done():
        open_task.cancel()
    with contextlib.suppress(BaseException):
        await open_task
    if open_task.cancelled() or open_task.exception() is not None:
        return
    with contextlib.suppress(BaseException):
        await open_task.result().aclose()
