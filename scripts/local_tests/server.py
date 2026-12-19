"""Fork server inside the warm container of ``make test-changed``. Started by ``host.py``, not by hand.

Importing AgentFlow's third-party packages takes longer than most test runs, and every pytest process needs them.
This server imports them once and forks each test run from that state. It holds no AgentFlow module, so a run always
sees the current source. ``scripts/mutation_forkserver.py`` explains what a forked child shares with its server.

    python server.py serve SOCKET ROOT MODULES     # MODULES caches the list of packages to import
    python server.py run SOCKET ARGUMENT...        # fork ``python ARGUMENT...``; exit as it does

The run stops when the standard input of ``run`` ends. ``host.py`` holds the other end, so a run cannot outlive it,
however it died.
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import select
import signal
import socket
import sys
import time

# What a typical database test module pulls in. The list only decides what is preloaded, never what a test can import.
_DISCOVERY = ("tests/integration/test_session_database_guard.py", "tests/component/test_extension_composition.py")
_STOP_GRACE_SECONDS = 20


def _run_client(path: str, argv: list[str]) -> int:
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(path)
        request = json.dumps({"argv": argv, "cwd": os.getcwd(), "env": dict(os.environ)}).encode()
        socket.send_fds(connection, [len(request).to_bytes(8, "big")], [1, 2])
        connection.sendall(request)

        def interrupt(*_: object) -> None:
            with contextlib.suppress(OSError):
                connection.send(b"i")

        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, interrupt)
        sources: list[socket.socket | int] = [connection, 0]
        while connection not in (ready := select.select(sources, [], [])[0]):
            if ready and not os.read(0, 1024):
                sources.remove(0)
                interrupt()
        status = connection.recv(16)
    return int(status) if status else 1


def _receive(connection: socket.socket) -> tuple[dict, list[int]]:
    header, descriptors, _, _ = socket.recv_fds(connection, 8, 2)
    size = int.from_bytes(header, "big")
    body = b""
    while len(body) < size:
        chunk = connection.recv(size - len(body))
        if not chunk:
            raise ConnectionError("The client left before sending its request")
        body += chunk
    return json.loads(body), descriptors


def _enter(request: dict, descriptors: list[int]) -> None:
    os.setsid()
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGCHLD):
        signal.signal(number, signal.SIG_DFL)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.dup2(descriptors[0], 1)
    os.dup2(descriptors[1], 2)
    for descriptor in (null, *descriptors):
        os.close(descriptor)
    os.chdir(request["cwd"])


def _supervise(connection: socket.socket, pid: int) -> None:
    """Pass interrupts on, report the exit status, and leave no process of the run behind."""
    deadline = None
    while True:
        readable, _, _ = select.select([connection], [], [], 0.02)
        if readable and deadline is None:
            # An interrupt, or the client is gone. Either way the run should stop.
            connection.recv(1)
            os.killpg(pid, signal.SIGINT)
            deadline = time.monotonic() + _STOP_GRACE_SECONDS
        if deadline is not None and time.monotonic() > deadline:
            os.killpg(pid, signal.SIGKILL)
        if os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
            continue
        # The exited child still holds its group id, so this can only reach what it left running.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pid, signal.SIGKILL)
        _, status = os.waitpid(pid, 0)
        code = os.waitstatus_to_exitcode(status)
        with contextlib.suppress(OSError):
            connection.sendall(str(code if code >= 0 else 128 - code).encode())
        return


def _serve(path: str, root: Path, modules: Path) -> None:
    sys.path.insert(0, str(root / "scripts"))
    import mutation_forkserver as forks  # noqa: PLC0415 - the client must start without it

    os.chdir(root)
    if not modules.exists():
        pid = os.fork()
        if pid == 0:
            sys.path.insert(0, str(root))
            forks._exit(forks._discover({"args": list(_DISCOVERY), "out": f"{modules}.new"}))
        os.waitpid(pid, 0)
        Path(f"{modules}.new").replace(modules)
    loaded = forks._preload(json.loads(modules.read_text()), root)
    if "error" in loaded:
        raise SystemExit(loaded["error"])
    print(f"Preloaded {loaded}", flush=True)
    with socket.socket(socket.AF_UNIX) as server:
        starting = Path(f"{path}.new")
        starting.unlink(missing_ok=True)
        server.bind(str(starting))
        server.listen()
        starting.replace(path)  # whoever sees the socket can connect to it
        while True:
            connection, _ = server.accept()
            with connection:
                try:
                    request, descriptors = _receive(connection)
                except (ConnectionError, ValueError):
                    continue
                pid = os.fork()
                if pid == 0:
                    server.close()
                    connection.close()
                    _enter(request, descriptors)
                    forks._reset_interpreter(request["env"], request["argv"])
                    forks._exit(forks._run_command(request["argv"]))
                for descriptor in descriptors:
                    os.close(descriptor)
                _supervise(connection, pid)


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["run", path, *argv]:
            sys.exit(_run_client(path, argv))
        case ["serve", path, root, modules]:
            _serve(path, Path(root), Path(modules))
        case _:
            sys.exit(__doc__)
