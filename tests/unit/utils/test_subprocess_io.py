"""``communicate_bounded`` returns output that fits its caps and kills a child that writes past them."""

import asyncio
import signal
import sys

import pytest

from agentflow_core.utils.subprocess_io import SubprocessOutputLimitError, communicate_bounded

_ECHO = "import sys; data = sys.stdin.buffer.read(); sys.stdout.buffer.write(data); sys.stderr.buffer.write(b'e' * 7)"
_FLOOD = "import sys\nwhile True:\n    sys.{pipe}.buffer.write(b'x' * 65536)\n    sys.{pipe}.buffer.flush()\n"


async def _spawn(script: str) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


async def test_output_that_exactly_fits_each_cap_is_returned_whole():
    process = await _spawn(_ECHO)
    payload = bytes(range(256)) * 400

    stdout, stderr = await asyncio.wait_for(
        communicate_bounded(process, payload, max_stdout_bytes=len(payload), max_stderr_bytes=7), timeout=60
    )

    assert (stdout, stderr) == (payload, b"e" * 7)
    assert process.returncode == 0


@pytest.mark.parametrize("pipe", ["stdout", "stderr"])
async def test_endless_output_past_a_cap_kills_and_reaps_the_child(pipe):
    process = await _spawn(_FLOOD.format(pipe=pipe))

    with pytest.raises(SubprocessOutputLimitError, match=f"Subprocess {pipe} exceeded its 100000-byte limit") as caught:
        await asyncio.wait_for(
            communicate_bounded(process, None, max_stdout_bytes=100_000, max_stderr_bytes=100_000), timeout=60
        )

    assert (caught.value.pipe, caught.value.max_bytes) == (pipe, 100_000)
    assert process.returncode == -signal.SIGKILL
