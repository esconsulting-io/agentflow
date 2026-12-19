"""Run pytest-xdist with workers forked from this process instead of started as new interpreters.

    python -m scripts.local_tests.forked_workers WORKERS [pytest arguments]

Meant for a process forked from ``server.py``: it and its workers then share the third-party packages that server
imported. The workers are forked before pytest starts, so each one begins with no AgentFlow or pytest state, as a new
interpreter would, and waits for xdist to connect.
"""

from __future__ import annotations

import json
import os
import signal
import sys


class _Worker:
    """The part of ``subprocess.Popen`` execnet uses, for a forked worker."""

    def __init__(self) -> None:
        worker_in, to_worker = os.pipe()
        from_worker, worker_out = os.pipe()
        self.pid = os.fork()
        if self.pid == 0:
            os.close(to_worker)
            os.close(from_worker)
            _become_worker(worker_in, worker_out)
        os.close(worker_in)
        os.close(worker_out)
        self.stdin = os.fdopen(to_worker, "wb", buffering=0)
        self.stdout = os.fdopen(from_worker, "rb")
        self.returncode: int | None = None

    def connect(self) -> None:
        """Give the worker the environment a process started now would inherit."""
        self.stdin.write(json.dumps(dict(os.environ)).encode() + b"\n")

    def wait(self) -> int:
        if self.returncode is None:
            _, status = os.waitpid(self.pid, 0)
            self.returncode = os.waitstatus_to_exitcode(status)
        return self.returncode

    def kill(self) -> None:
        if self.returncode is None:
            os.kill(self.pid, signal.SIGKILL)


_waiting: list[_Worker] = []


def _become_worker(worker_in: int, worker_out: int) -> None:
    from mutation_forkserver import (  # noqa: PLC0415 - loaded by the server already
        _exit,
        _reset_interpreter,
        _run_command,
    )

    # A worker that kept its siblings' pipes open would stop them from noticing that the controller is gone.
    for other in _waiting:
        other.stdin.close()
        other.stdout.close()
    os.dup2(worker_in, 0)
    os.dup2(worker_out, 1)
    os.close(worker_in)
    os.close(worker_out)
    line = bytearray()
    while not line.endswith(b"\n"):
        byte = os.read(0, 1)
        if not byte:
            os._exit(0)
        line += byte
    argv = ["-c", "import sys;exec(eval(sys.stdin.readline()))"]
    _reset_interpreter(json.loads(line), argv)
    _exit(_run_command(argv))


def main(count: int, arguments: list[str]) -> int:
    _waiting.extend(_Worker() for _ in range(count))

    from execnet import gateway_io  # noqa: PLC0415 - after the forks

    class ForkedIO(gateway_io.Popen2IOMaster):
        def __init__(self, args, execmodel) -> None:  # noqa: ANN001, ARG002 - execnet's signature
            self.popen = worker = _waiting.pop(0)
            worker.connect()
            gateway_io.Popen2IO.__init__(self, worker.stdin, worker.stdout, execmodel=execmodel)

    gateway_io.Popen2IOMaster = ForkedIO

    import pytest  # noqa: PLC0415 - after the forks

    # Every worker forks up front, so a crashed one cannot be replaced.
    return int(pytest.main(["-n", str(count), "--max-worker-restart=0", *arguments]))


if __name__ == "__main__":
    sys.exit(main(int(sys.argv[1]), sys.argv[2:]))
