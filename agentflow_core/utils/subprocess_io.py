"""Bounded subprocess I/O: ``communicate_bounded`` replaces ``Process.communicate`` where output must stay capped.

``Process.communicate()`` buffers everything a child writes. A child that streams without end, or prints far more than
expected, grows that buffer until the replica runs out of memory. ``communicate_bounded`` feeds stdin and drains
stdout and stderr concurrently, keeping at most ``cap`` bytes per pipe. The first byte past a cap kills the child and
raises ``SubprocessOutputLimitError``; output is never silently truncated.
"""

import asyncio
from contextlib import suppress
from typing import Literal

from agentflow_core.utils.async_tasks import cancel_and_drain

_READ_CHUNK_BYTES = 64 * 1024


class SubprocessOutputLimitError(RuntimeError):
    """A child wrote more than its declared byte cap to one pipe and was killed."""

    def __init__(self, pipe: Literal["stdout", "stderr"], max_bytes: int) -> None:
        super().__init__(f"Subprocess {pipe} exceeded its {max_bytes}-byte limit; the process was killed.")
        self.pipe = pipe
        self.max_bytes = max_bytes


async def _feed_stdin(stdin: asyncio.StreamWriter | None, data: bytes | None) -> None:
    if stdin is None:
        return
    # Same tolerance as ``Process.communicate``: a child that exits before reading all input is judged by its exit.
    with suppress(BrokenPipeError, ConnectionResetError):
        if data:
            stdin.write(data)
            await stdin.drain()
    stdin.close()


async def _read_capped(
    process: asyncio.subprocess.Process,
    stream: asyncio.StreamReader | None,
    pipe: Literal["stdout", "stderr"],
    max_bytes: int,
) -> bytes:
    if stream is None:  # not opened as a pipe (DEVNULL or inherited): nothing to read
        return b""
    chunks: list[bytes] = []
    size = 0
    # Read at most max_bytes + 1 so an over-size stream is told apart from one that exactly fits.
    while chunk := await stream.read(min(_READ_CHUNK_BYTES, max_bytes + 1 - size)):
        chunks.append(chunk)
        size += len(chunk)
        if size > max_bytes:
            with suppress(ProcessLookupError):
                process.kill()
            # Discard what the child wrote before it died: a paused pipe never reaches EOF, and the process
            # transport, and so ``process.wait()``, only finishes once every pipe has closed.
            while await stream.read(_READ_CHUNK_BYTES):
                pass
            raise SubprocessOutputLimitError(pipe, max_bytes)
    return b"".join(chunks)


async def communicate_bounded(
    process: asyncio.subprocess.Process,
    stdin_data: bytes | None,
    *,
    max_stdout_bytes: int,
    max_stderr_bytes: int,
) -> tuple[bytes, bytes]:
    """Send ``stdin_data``, collect stdout and stderr up to their caps, and wait for the child to exit.

    A pipe that was not opened reads as ``b""``. Over a cap the child is killed, both pipes are drained to EOF without
    keeping more than their caps, the child is reaped, and ``SubprocessOutputLimitError`` is raised. On cancellation
    the I/O tasks are stopped and drained; stopping the child stays with the caller, as with ``Process.communicate``.
    """
    if max_stdout_bytes < 0 or max_stderr_bytes < 0:
        raise ValueError("Subprocess output caps must be non-negative")
    feed = asyncio.ensure_future(_feed_stdin(process.stdin, stdin_data))
    stdout = asyncio.ensure_future(_read_capped(process, process.stdout, "stdout", max_stdout_bytes))
    stderr = asyncio.ensure_future(_read_capped(process, process.stderr, "stderr", max_stderr_bytes))
    try:
        # Every task runs to completion even after one fails, so a killed child's pipes still reach EOF.
        await asyncio.gather(feed, stdout, stderr, return_exceptions=True)
        await process.wait()
    except BaseException:
        await cancel_and_drain((feed, stdout, stderr))
        raise
    for task in (feed, stdout, stderr):
        if (error := task.exception()) is not None:
            raise error
    return stdout.result(), stderr.result()
