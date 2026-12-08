"""``ProcessFrameChannel`` and the worker launcher against real child processes (no sandbox runtime needed)."""

from __future__ import annotations

import resource
import sys
import time

import pytest

from framework.tools.sandbox.channel import (
    ChannelLimits,
    SandboxChannelClosedError,
    SandboxWorkerOutputLimitError,
    SandboxWorkerProtocolError,
    SandboxWorkerTimeoutError,
    WorkerResourceLimits,
    spawn_channel_worker,
)

_LIMITS = ChannelLimits(max_frame_bytes=64 * 1024, diagnostic_tail_bytes=1024)


def _spawn(program: str, *, resources: WorkerResourceLimits | None = None):
    return spawn_channel_worker(
        [sys.executable, "-I", "-c", program],
        env={},
        limits=_LIMITS,
        resources=resources or WorkerResourceLimits(),
    )


def _receive(program: str, *, timeout: float = 20.0, resources: WorkerResourceLimits | None = None):
    process, channel = _spawn(program, resources=resources)
    try:
        return channel.receive(deadline=time.monotonic() + timeout), channel.diagnostics()
    finally:
        channel.close()
        process.kill()
        process.wait()


def test_frames_come_only_from_fd_3_and_user_output_is_a_bounded_tail() -> None:
    frame, diagnostics = _receive(
        "import os, sys\n"
        "sys.stdout.write('{\"forged\": true}\\n' * 100000); sys.stdout.flush()\n"
        "sys.stderr.write('e' * 2_000_000); sys.stderr.flush()\n"
        "os.write(3, b'{\"genuine\": true}\\n')\n"
    )

    assert frame == {"genuine": True}
    assert len(diagnostics.encode()) <= _LIMITS.diagnostic_tail_bytes


def test_an_unterminated_frame_past_the_cap_raises_the_output_limit_error() -> None:
    process, channel = _spawn("import os, time\nos.write(3, b'x' * (1 << 20))\ntime.sleep(30)\n")
    try:
        with pytest.raises(SandboxWorkerOutputLimitError, match="65536-byte output limit"):
            channel.receive(deadline=time.monotonic() + 20)
    finally:
        channel.close()
        process.kill()
        process.wait()


def test_a_non_object_frame_is_a_protocol_error() -> None:
    process, channel = _spawn("import os, time\nos.write(3, b'[1, 2]\\n')\ntime.sleep(30)\n")
    try:
        with pytest.raises(SandboxWorkerProtocolError, match="non-object frame"):
            channel.receive(deadline=time.monotonic() + 20)
    finally:
        channel.close()
        process.kill()
        process.wait()


def test_a_worker_that_exits_closes_the_channel_and_keeps_its_last_output() -> None:
    process, channel = _spawn("import sys\nsys.stderr.write('boom at startup')\n")
    try:
        with pytest.raises(SandboxChannelClosedError):
            channel.receive(deadline=time.monotonic() + 20)
        assert "boom at startup" in channel.diagnostics()
    finally:
        channel.close()
        process.wait()


def test_a_silent_worker_times_out() -> None:
    process, channel = _spawn("import time\ntime.sleep(30)\n")
    try:
        with pytest.raises(SandboxWorkerTimeoutError):
            channel.receive(deadline=time.monotonic() + 0.5)
    finally:
        channel.close()
        process.kill()
        process.wait()


@pytest.mark.protected_behavior("sandbox-channel-worker-runs-under-resource-limits")
def test_the_worker_runs_under_its_resource_limits() -> None:
    limits = WorkerResourceLimits(open_files=64, cpu_seconds=120, data_bytes=2 * 1024 * 1024 * 1024)
    frame, _ = _receive(
        "import json, os, resource\n"
        "names = ('RLIMIT_NOFILE', 'RLIMIT_CPU', 'RLIMIT_CORE', 'RLIMIT_DATA')\n"
        "os.write(3, json.dumps({n: resource.getrlimit(getattr(resource, n))[0] for n in names}).encode() + b'\\n')\n",
        resources=limits,
    )

    assert frame["RLIMIT_NOFILE"] == 64
    assert frame["RLIMIT_CPU"] == 120
    assert frame["RLIMIT_CORE"] == 0
    if sys.platform.startswith("linux"):
        assert frame["RLIMIT_DATA"] == limits.data_bytes
    else:
        assert frame["RLIMIT_DATA"] == resource.getrlimit(resource.RLIMIT_DATA)[0]
