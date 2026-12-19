"""Start a child Python process without paying for its imports again.

A test that needs another process (a crash, a restart, a fresh composition) spends 4 to 10 s of CPU importing the
application before the child does anything. ``create_fast_child`` and ``run_fast_child`` take the place of
``asyncio.create_subprocess_exec(sys.executable, ...)`` and ``subprocess.run([sys.executable, ...])``: the child is
forked by a server (``tests/fixtures/child_server.py``) that has finished the imports. It is a real process with its
own pid, descriptors, environment and memory, and it really dies: ``os._exit``, SIGKILL and exit statuses behave as
for any other child.

One server serves a whole test run, all pytest-xdist workers included. ``tests/conftest.py`` starts it when the tests
that were collected can use it, so it imports while the first tests run, and it ends with the run.

``warm=False`` gives a child with no first-party module loaded, for a test of what an import or a startup does.
``warm=True`` also skips the first-party imports of a ``-m module`` or script entry point, for children that start with
the same environment. ``varies`` names variables that differ from child to child, such as the tenant a test created,
and that the application reads only when it runs. ``child_server.py`` explains what makes that safe.

``cold=True`` starts an ordinary process; so does a platform where forking is not safe (macOS) and a child that needs
another interpreter setup. Keep at least one test of each entry point cold.
"""

from __future__ import annotations

import _socket
import asyncio
from collections.abc import Mapping
import contextlib
import fcntl
import functools
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time

# The originals: a test may route the product's own child processes here by replacing these.
_start_cold = asyncio.create_subprocess_exec
_popen = subprocess.Popen
_REPO_ROOT = Path(__file__).resolve().parents[2]
_START_SECONDS = 180
_READY = "The child process is ready."
# Read by the interpreter or by a third-party package while it is imported, which the server has already done.
_IMPORT_TIME_VARIABLES = ("PYTHON", "LITELLM_", "TIKTOKEN_", "CUSTOM_TIKTOKEN_")
_APPLIED_BY_CHILD = frozenset({"PYTHONPATH", "PYTHONPYCACHEPREFIX"})
# python-dotenv reads this on every call.
_READ_WHEN_USED = frozenset({"PYTHON_DOTENV_DISABLED"})


def _import_time_environment(environment: Mapping[str, str]) -> dict[str, str]:
    return {
        name: value
        for name, value in environment.items()
        if name.startswith(_IMPORT_TIME_VARIABLES) and name not in _APPLIED_BY_CHILD | _READ_WHEN_USED
    }


@functools.cache
def _directory() -> Path:
    """Where this test run keeps its server; every pytest-xdist worker of a run gets the same one."""
    run = os.environ.get("PYTEST_XDIST_TESTRUNUID")
    if run is None:
        return Path(tempfile.mkdtemp(prefix="agentflow-children-"))
    directory = Path(tempfile.gettempdir()) / f"agentflow-children-{run}"
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory


def start_server() -> None:
    """Start the run's server unless it was started already, without waiting for it."""
    if sys.platform != "linux":
        return
    directory = _directory()
    with (directory / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if (directory / "environment.json").exists():
            return
        modules = [name for name, module in list(sys.modules.items()) if module is not None and name != "__main__"]
        (directory / "preload.json").write_text(json.dumps(modules))
        # The server must outlive the xdist worker that happens to start it, but not the run.
        owner = os.getppid() if "PYTEST_XDIST_WORKER" in os.environ else os.getpid()
        script = str(Path(__file__).with_name("child_server.py"))
        with (directory / "log").open("wb") as log:
            _popen(
                [sys.executable, script, str(_REPO_ROOT), str(directory), str(owner)],
                cwd=_REPO_ROOT,
                # Every child puts its own PYTHONPATH in front of the server's search path.
                env={name: value for name, value in os.environ.items() if name != "PYTHONPATH"},
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )
        (directory / "environment.json").write_text(json.dumps(_import_time_environment(os.environ)))


def _can_fork(environment: Mapping[str, str]) -> bool:
    """Whether a child with this environment can come from the server; waits until the server is ready."""
    if sys.platform != "linux":
        return False
    start_server()
    directory = _directory()
    if _import_time_environment(environment) != json.loads((directory / "environment.json").read_text()):
        return False
    deadline = time.monotonic() + _START_SECONDS
    while not (directory / "socket").exists():
        if (directory / "failed").exists() or time.monotonic() > deadline:
            raise RuntimeError(f"The child process server did not start:\n{(directory / 'log').read_text()}")
        time.sleep(0.02)
    return True


def _request(
    argv: tuple[str, ...],
    *,
    warm: bool,
    varies: tuple[str, ...],
    cwd: Path | str,
    env: Mapping[str, str],
    descriptors: list[int],
) -> socket.socket:
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        # pytest-socket keeps tests on loopback by replacing ``socket.socket.connect``, and knows no Unix sockets. This
        # one only reaches the run's own server.
        _socket.socket.connect(connection, str(_directory() / "socket"))
        request = {
            "argv": argv,
            "warm": warm and argv[0] != "-c",
            "varies": varies,
            "cwd": str(cwd),
            "env": dict(env),
        }
        data = json.dumps(request).encode() + b"\n"
        sent = socket.send_fds(connection, [data], descriptors)
        connection.sendall(data[sent:])
    except BaseException:
        connection.close()
        raise
    return connection


def run_fast_child(
    *argv: str,
    warm: bool,
    varies: tuple[str, ...] = (),
    cold: bool = False,
    cwd: Path | str,
    env: Mapping[str, str],
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    """``subprocess.run([sys.executable, *argv], text=True, capture_output=True, ...)``."""
    command = [sys.executable, *argv]
    if cold or not _can_fork(env):
        return subprocess.run(command, cwd=cwd, env=env, text=True, capture_output=True, timeout=timeout)
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryFile("w+") as stdout, tempfile.TemporaryFile("w+") as stderr:
        with open(os.devnull) as stdin:
            descriptors = [stdin.fileno(), stdout.fileno(), stderr.fileno()]
            connection = _request(argv, warm=warm, varies=varies, cwd=cwd, env=env, descriptors=descriptors)
        status = None
        with connection, connection.makefile("rb") as replies:  # closing it kills a child that is still running
            while status is None:
                connection.settimeout(max(deadline - time.monotonic(), 0.001))
                try:
                    reply = replies.readline()
                except TimeoutError:
                    raise subprocess.TimeoutExpired(command, timeout) from None
                if not reply:
                    raise RuntimeError(f"The child process server failed:\n{(_directory() / 'log').read_text()}")
                status = json.loads(reply).get("status")
        stdout.seek(0)
        stderr.seek(0)
        return subprocess.CompletedProcess(command, status, stdout.read(), stderr.read())


class FastChild:
    """The part of ``asyncio.subprocess.Process`` the tests use, for a child forked by the server."""

    stdin = None

    def __init__(
        self,
        pid: int,
        stdout: asyncio.StreamReader | None,
        stderr: asyncio.StreamReader | None,
        replies: asyncio.StreamReader,
        control: asyncio.StreamWriter,
    ) -> None:
        self.pid = pid
        self.stdout = stdout
        self.stderr = stderr
        self.returncode: int | None = None
        self._control = control
        self._exited = asyncio.ensure_future(self._watch(replies))

    async def _watch(self, replies: asyncio.StreamReader) -> int:
        reply = await replies.readline()
        self._control.close()
        if not reply:
            raise RuntimeError(f"The child process server failed:\n{(_directory() / 'log').read_text()}")
        self.returncode = json.loads(reply)["status"]
        assert self.returncode is not None
        return self.returncode

    async def wait(self) -> int:
        return await asyncio.shield(self._exited)

    async def communicate(self) -> tuple[bytes | None, bytes | None]:
        async def read(stream: asyncio.StreamReader | None) -> bytes | None:
            return None if stream is None else await stream.read()

        stdout, stderr = await asyncio.gather(read(self.stdout), read(self.stderr))
        await self.wait()
        return stdout, stderr

    def send_signal(self, number: int) -> None:
        if self.returncode is not None:
            raise ProcessLookupError
        # The server delivers it, so a pid that was reused is never signalled.
        self._control.write(bytes([number]))

    def terminate(self) -> None:
        self.send_signal(signal.SIGTERM)

    def kill(self) -> None:
        self.send_signal(signal.SIGKILL)


def report_ready() -> None:
    """Called by a child once it has started up; see ``reports_ready``."""
    print(_READY, flush=True)


async def create_fast_child(
    *argv: str,
    warm: bool,
    varies: tuple[str, ...] = (),
    cold: bool = False,
    reports_ready: bool = False,
    cwd: Path | str,
    env: Mapping[str, str],
    stdout: int,
    stderr: int,
) -> asyncio.subprocess.Process | FastChild:
    """``asyncio.create_subprocess_exec(sys.executable, *argv, ...)`` with ``stdin`` closed.

    With ``reports_ready`` it returns when the child calls ``report_ready``, so a deadline the test sets afterwards
    covers what the child does and not how long a busy machine takes to import the application. A child that exits
    without reporting fails the test with its output, and so does one that has not reported after three minutes.
    """
    process = await _create(*argv, warm=warm, varies=varies, cold=cold, cwd=cwd, env=env, stdout=stdout, stderr=stderr)
    if reports_ready:
        await _wait_until_ready(process)
    return process


async def _wait_until_ready(process: asyncio.subprocess.Process | FastChild) -> None:
    assert process.stdout is not None
    output = b""
    ready = False
    try:
        async with asyncio.timeout(_START_SECONDS):
            while not ready and (line := await process.stdout.readline()):
                ready = line.endswith(f"{_READY}\n".encode())
                output += line
            if not ready:
                await process.wait()
    except TimeoutError:
        output += f"(not ready after {_START_SECONDS} s)".encode()
    finally:
        if not ready and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    if not ready:
        raise AssertionError(
            f"The child ended with {process.returncode} before it was ready:\n{output.decode()[-9000:]}"
        )


async def _create(
    *argv: str,
    warm: bool,
    varies: tuple[str, ...],
    cold: bool,
    cwd: Path | str,
    env: Mapping[str, str],
    stdout: int,
    stderr: int,
) -> asyncio.subprocess.Process | FastChild:
    if cold or not await asyncio.to_thread(_can_fork, env):
        return await _start_cold(
            sys.executable, *argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr
        )
    loop = asyncio.get_running_loop()
    given: list[int] = [os.open(os.devnull, os.O_RDONLY)]
    streams: list[asyncio.StreamReader | None] = []
    try:
        for target in (stdout, stderr):
            if target == subprocess.PIPE:
                read_end, write_end = os.pipe()
                given.append(write_end)
                stream = asyncio.StreamReader()
                await loop.connect_read_pipe(
                    functools.partial(asyncio.StreamReaderProtocol, stream), os.fdopen(read_end, "rb", 0)
                )
                streams.append(stream)
            elif target == subprocess.STDOUT:
                given.append(os.dup(given[1]))
                streams.append(None)
            else:
                given.append(os.open(os.devnull, os.O_WRONLY) if target == subprocess.DEVNULL else os.dup(target))
                streams.append(None)
        connection = _request(argv, warm=warm, varies=varies, cwd=cwd, env=env, descriptors=given)
    finally:
        for descriptor in given:
            with contextlib.suppress(OSError):
                os.close(descriptor)
    replies, control = await asyncio.open_unix_connection(sock=connection)
    started = await replies.readline()
    if not started:
        raise RuntimeError(f"The child process server failed:\n{(_directory() / 'log').read_text()}")
    return FastChild(json.loads(started)["pid"], *streams, replies, control)
