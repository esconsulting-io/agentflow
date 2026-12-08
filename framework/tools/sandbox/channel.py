"""The host side of a sandbox worker's RPC channel, and its contract.

A sandbox worker runs untrusted code, so every byte the host reads from it is bounded, and the RPC frames travel on
a channel user code cannot write to. ``SandboxChannel`` is that contract, independent of the runtime behind it:

- ``send`` writes one request frame to the worker.
- ``receive`` returns the next frame the *runtime* wrote. Output user code writes (console, stdout, stderr) is never
  read as a frame; it is drained into a bounded tail that ``diagnostics`` returns.
- A frame larger than ``ChannelLimits.max_frame_bytes`` raises ``SandboxWorkerOutputLimitError``; a missed deadline
  raises ``SandboxWorkerTimeoutError``; a frame that is not a JSON object raises ``SandboxWorkerProtocolError``.
  The owner of the channel kills the worker on any of them.
- User output never blocks a frame: the channel drains it while it waits, whatever its volume.

``ProcessFrameChannel`` implements it for subprocess runtimes (the Deno runner): requests go to the worker's stdin,
frames come back on a dedicated pipe at fd 3 that the runner opens before it revokes its own write permission and
loads user code, and the worker's stdout and stderr are drained into the diagnostic tail. ``spawn_channel_worker``
starts such a worker through ``worker_launcher.py``, which applies ``WorkerResourceLimits`` before the runtime loads.
The contract tests in ``tests/contracts/sandbox_channel`` pin this behaviour for every runtime.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
import contextlib
from dataclasses import dataclass
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import time
from typing import Any, Protocol

_READ_CHUNK_BYTES = 65536
_LAUNCHER = Path(__file__).with_name("worker_launcher.py")


class SandboxWorkerTimeoutError(TimeoutError):
    """A sandbox worker RPC exceeded its deadline; the worker process was killed."""


class SandboxWorkerProtocolError(RuntimeError):
    """A sandbox worker sent a frame that is not a JSON object; the worker process was killed."""


class SandboxWorkerOutputLimitError(SandboxWorkerProtocolError):
    """A sandbox worker sent a frame larger than the channel allows; the worker process was killed."""


class SandboxChannelClosedError(RuntimeError):
    """The worker closed its frame channel (it exited or crashed)."""


@dataclass(frozen=True)
class ChannelLimits:
    """Bounds on what the host buffers from one worker."""

    max_frame_bytes: int = 16 * 1024 * 1024
    diagnostic_tail_bytes: int = 4096


@dataclass(frozen=True)
class WorkerResourceLimits:
    """Kernel resource limits applied to a worker process before its runtime loads.

    ``data_bytes`` maps to ``RLIMIT_DATA`` and is applied on Linux only. ``RLIMIT_AS`` is deliberately not used: V8
    reserves far more address space than it commits (pointer-compression cage, WebAssembly guard regions), so an
    address-space cap kills the runtime at startup without bounding real memory use.
    """

    open_files: int = 256
    cpu_seconds: int = 3600
    data_bytes: int | None = None

    def launcher_arguments(self) -> list[str]:
        arguments = [
            f"RLIMIT_NOFILE={self.open_files}",
            f"RLIMIT_CPU={self.cpu_seconds}",
            "RLIMIT_CORE=0",
        ]
        if self.data_bytes is not None and sys.platform.startswith("linux"):
            arguments.append(f"RLIMIT_DATA={self.data_bytes}")
        return arguments


class SandboxChannel(Protocol):
    """Host side of one worker's RPC channel; see the module docstring for the contract."""

    def send(self, frame: Mapping[str, Any]) -> None: ...

    def receive(self, *, deadline: float) -> dict[str, Any]: ...

    def diagnostics(self) -> str: ...

    def close(self) -> None: ...


class ProcessFrameChannel:
    """``SandboxChannel`` over a subprocess: requests on stdin, frames on fd 3, user output drained and bounded."""

    def __init__(self, process: subprocess.Popen[bytes], *, frame_fd: int, limits: ChannelLimits) -> None:
        if process.stdin is None or process.stdout is None or process.stderr is None:
            raise RuntimeError("Sandbox worker stdio pipes were not created")
        self._process = process
        self._stdin = process.stdin
        self._frame_fd = frame_fd
        self._limits = limits
        self._frame_buffer = bytearray()
        self._diagnostic_tail: deque[int] = deque(maxlen=limits.diagnostic_tail_bytes)
        self._selector = selectors.DefaultSelector()
        self._selector.register(frame_fd, selectors.EVENT_READ, "frame")
        self._selector.register(process.stdout, selectors.EVENT_READ, "output")
        self._selector.register(process.stderr, selectors.EVENT_READ, "output")
        self._closed = False

    def send(self, frame: Mapping[str, Any]) -> None:
        self._stdin.write((json.dumps(frame, separators=(",", ":")) + "\n").encode("utf-8"))
        self._stdin.flush()

    def receive(self, *, deadline: float) -> dict[str, Any]:
        if self._closed:
            raise SandboxChannelClosedError("Sandbox worker channel is closed")
        while True:
            frame = self._next_buffered_frame()
            if frame is not None:
                return frame
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SandboxWorkerTimeoutError("Sandbox worker RPC timed out")
            ready = self._selector.select(timeout=remaining)
            if not ready:
                raise SandboxWorkerTimeoutError("Sandbox worker RPC timed out")
            for key, _events in ready:
                chunk = os.read(key.fd, _READ_CHUNK_BYTES)
                if key.data == "output":
                    if chunk:
                        self._diagnostic_tail.extend(chunk)
                    else:
                        self._selector.unregister(key.fileobj)
                    continue
                if not chunk:
                    raise SandboxChannelClosedError("Sandbox worker closed its frame channel")
                self._frame_buffer.extend(chunk)
                unterminated = len(self._frame_buffer) - (self._frame_buffer.rfind(b"\n") + 1)
                if unterminated > self._limits.max_frame_bytes:
                    raise SandboxWorkerOutputLimitError(
                        f"Sandbox worker frame exceeds the {self._limits.max_frame_bytes}-byte output limit"
                    )

    def _next_buffered_frame(self) -> dict[str, Any] | None:
        while True:
            newline_index = self._frame_buffer.find(b"\n")
            if newline_index < 0:
                return None
            if newline_index > self._limits.max_frame_bytes:
                raise SandboxWorkerOutputLimitError(
                    f"Sandbox worker frame exceeds the {self._limits.max_frame_bytes}-byte output limit"
                )
            line = bytes(self._frame_buffer[:newline_index])
            del self._frame_buffer[: newline_index + 1]
            if not line.strip():
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                data = None
            if not isinstance(data, dict):
                raise SandboxWorkerProtocolError(f"Sandbox worker sent a non-object frame: {line[:200]!r}")
            return data

    def diagnostics(self) -> str:
        """The last ``diagnostic_tail_bytes`` of the worker's stdout and stderr, interleaved as read."""
        self._drain_available_output()
        return bytes(self._diagnostic_tail).decode("utf-8", errors="replace").strip()

    def _drain_available_output(self) -> None:
        if self._closed:
            return
        for key, _events in self._selector.select(timeout=0):
            if key.data != "output":
                continue
            chunk = os.read(key.fd, _READ_CHUNK_BYTES)
            if chunk:
                self._diagnostic_tail.extend(chunk)
            else:
                self._selector.unregister(key.fileobj)

    def close(self) -> None:
        """Release the channel's pipes; the worker process itself belongs to the caller."""
        if self._closed:
            return
        self._drain_available_output()
        self._closed = True
        self._selector.close()
        with contextlib.suppress(OSError):
            os.close(self._frame_fd)


def spawn_channel_worker(
    argv: list[str],
    *,
    env: Mapping[str, str],
    limits: ChannelLimits,
    resources: WorkerResourceLimits,
) -> tuple[subprocess.Popen[bytes], ProcessFrameChannel]:
    """Start ``argv`` with its frame pipe on fd 3 and ``resources`` applied; return the process and its channel."""
    frame_read, frame_write = os.pipe()
    try:
        launcher = [
            sys.executable,
            "-I",
            "-S",
            str(_LAUNCHER),
            str(frame_write),
            *resources.launcher_arguments(),
            "--",
            *argv,
        ]
        process = subprocess.Popen(
            launcher,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            env=dict(env),
            pass_fds=(frame_write,),
        )
    except BaseException:
        os.close(frame_read)
        raise
    finally:
        os.close(frame_write)
    try:
        return process, ProcessFrameChannel(process, frame_fd=frame_read, limits=limits)
    except BaseException:
        process.kill()
        process.wait()
        os.close(frame_read)
        raise


__all__ = [
    "ChannelLimits",
    "ProcessFrameChannel",
    "SandboxChannel",
    "SandboxChannelClosedError",
    "SandboxWorkerOutputLimitError",
    "SandboxWorkerProtocolError",
    "SandboxWorkerTimeoutError",
    "WorkerResourceLimits",
    "spawn_channel_worker",
]
