"""Server behind ``tests/fixtures/fast_child.py``: forks test children that skip the imports. Not run by hand.

Run as ``python tests/fixtures/child_server.py <checkout> <directory> <owner pid>``. It reads the third-party modules
to import from ``<directory>/preload.json``, imports them, listens on ``<directory>/socket`` and serves until the
process ``<owner pid>`` (the pytest run) is gone. ``scripts/mutation_forkserver.py`` does the same for the mutation
gate; this server reuses how it runs a command and exits.

One connection is one child. The client sends a JSON request with the child's stdin, stdout and stderr attached, and
gets ``{"pid"}`` and, when the child has exited, ``{"status"}`` with ``Popen.returncode`` semantics. While the child
runs the client may send ``{"signal": n}``; if it hangs up instead, the child is killed.

Children are forked from one of two kinds of process:

- **This one**, with third-party modules only. No first-party module is loaded, so the child composes the
  application exactly as a fresh interpreter does.
- **A warm process**, for a request with ``"warm": true``. It is itself forked from this one, takes the request's
  environment, imports the entry point without running it, and then forks every child that asks for the same entry
  point *and the same environment*, so whatever the imports read from the environment is right for each child. Only the
  variables a request names in ``"varies"`` may differ, and the imports must not have read those.
  It refuses, and the children come from this process instead, when the imports read such a variable, started a thread
  or created a process identity nobody renews (``_PROCESS_IDENTITIES``).
"""

from __future__ import annotations

import contextlib
import gc
import importlib
import json
import os
from pathlib import Path
import random
import runpy
import select
import shutil
import signal
import socket
import sys
import tempfile
import threading
import traceback

_ROOT = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(_ROOT / "scripts"))  # mutation_forkserver removes this entry again
sys.path.remove(str(Path(__file__).resolve().parent))

from cold_import_worker import (  # noqa: E402 - loaded by mutation_forkserver
    _is_first_party,
    _loaded_from_checkout,
    first_party_tops,
    fork_safe_preloads,
)
from mutation_forkserver import _exit, _pytest_plugin_tops, _run_command  # noqa: E402

_BASE_PATH = list(sys.path)
_OWN_MODULES = frozenset({"__main__", "__mp_main__", "cold_import_worker", "mutation_forkserver"})
_MAX_REQUEST = 1 << 20
_MAX_WARM = 8


def _renew_job_claim_owners(module) -> None:
    host, pid = socket.gethostname(), os.getpid()
    module.PROCESS_CLAIM_OWNER_ID = f"{host}:{pid}:{module.uuid4()}"
    module.PROVIDER_POLL_OWNER_ID = f"{host}:{pid}:provider-poll:{module.uuid4()}"


# First-party modules that create an identity for their process when imported, and what gives a forked child its own.
# Two children that shared one could renew each other's leases, which the crash tests exist to rule out.
_PROCESS_IDENTITIES = {
    "framework.batch.job_store": _renew_job_claim_owners,
    "framework.storage.kb_storage_writes": lambda _module: None,  # compares os.getpid() on use and renews itself
}


# What to run, the connection that asked for it, and the child's three standard descriptors.
_Request = tuple[dict, socket.socket, list[int]]


def _close(*descriptors: int) -> None:
    for descriptor in descriptors:
        with contextlib.suppress(OSError):
            os.close(descriptor)


def _receive(connection: socket.socket) -> tuple[dict, list[int]]:
    """One request: a JSON line, with the three standard descriptors attached to its first byte."""
    data, descriptors, _, _ = socket.recv_fds(connection, _MAX_REQUEST, 3)
    while data and not data.endswith(b"\n"):
        chunk = connection.recv(_MAX_REQUEST)
        if not chunk:
            break
        data += chunk
    if not data.endswith(b"\n") or len(descriptors) != 3:
        _close(*descriptors)
        raise ConnectionError("The client hung up before it sent a whole request")
    return json.loads(data), descriptors


def _send(connection: socket.socket, message: dict) -> None:
    with contextlib.suppress(OSError):  # the client is gone; its hang-up is handled where it is read
        connection.sendall(json.dumps(message).encode() + b"\n")


def _become(request: dict) -> None:
    """Give this fork the working directory, environment, search path and random state of the requested process."""
    os.chdir(request["cwd"])
    os.environ.clear()
    os.environ.update(request["env"])
    argv = request["argv"]
    entry = {"-c": "", "-m": os.getcwd()}.get(argv[0])
    if entry is None:
        entry = str(Path(argv[0]).resolve().parent)
    pythonpath = [path for path in os.environ.get("PYTHONPATH", "").split(os.pathsep) if path]
    sys.path[:] = [entry, *pythonpath, *_BASE_PATH]
    sys.pycache_prefix = os.environ.get("PYTHONPYCACHEPREFIX") or None
    sys.path_importer_cache.clear()
    importlib.invalidate_caches()
    tempfile.tempdir = None


def _reseed() -> None:
    random.seed()
    if (numpy_random := sys.modules.get("numpy.random")) is not None:
        numpy_random.seed()


class _Children:
    """The children forked by this process, each with the connection that asked for it."""

    def __init__(self) -> None:
        self.connections: dict[int, socket.socket] = {}
        self.wake, wake = os.pipe()
        os.set_blocking(self.wake, False)
        os.set_blocking(wake, False)
        self._wake_writer = wake
        signal.signal(signal.SIGCHLD, lambda *_: None)
        signal.set_wakeup_fd(wake, warn_on_full_buffer=False)

    def leave(self) -> None:
        """Forget, in a fresh fork, everything that belongs to the process it was forked from."""
        signal.set_wakeup_fd(-1)
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        _close(self.wake, self._wake_writer)
        for connection in self.connections.values():
            connection.close()

    def start(self, request: dict, connection: socket.socket, descriptors: list[int], abandon, renew) -> None:
        sys.stdout.flush()
        sys.stderr.flush()
        pid = os.fork()
        if pid == 0:
            code = 1
            try:
                self.leave()
                abandon()
                connection.close()
                os.setsid()
                signal.signal(signal.SIGINT, signal.default_int_handler)
                for target, descriptor in enumerate(descriptors):
                    os.dup2(descriptor, target)
                _close(*descriptors)
                renew(request)
                _reseed()
                code = _run_command(request["argv"])
            except BaseException:  # noqa: BLE001 - never return into the server's loop
                traceback.print_exc()
            _exit(code)
        _close(*descriptors)
        self.connections[pid] = connection
        _send(connection, {"pid": pid})

    def reap(self) -> None:
        with contextlib.suppress(BlockingIOError):
            while os.read(self.wake, 4096):
                pass
        for pid in list(self.connections):
            reaped, status = os.waitpid(pid, os.WNOHANG)
            if reaped:
                connection = self.connections.pop(pid)
                _send(connection, {"status": os.waitstatus_to_exitcode(status)})
                connection.close()

    def obey(self, connection: socket.socket) -> None:
        """Deliver the signals a client sent; a client that hung up no longer wants its child."""
        pid = next((pid for pid, owner in self.connections.items() if owner is connection), None)
        if pid is None:
            return
        try:
            data = connection.recv(4096)
        except OSError:
            data = b""
        # One byte is one signal, so no read can end inside one. The child is ours and unreaped: its pid is not reused.
        for number in data:
            os.kill(pid, number)
        if not data:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            self.connections.pop(pid).close()

    def kill(self) -> None:
        for pid in self.connections:
            os.kill(pid, signal.SIGKILL)
        for pid in self.connections:
            os.waitpid(pid, 0)


def _import_entry_point(argv: list[str], varies: list[str]) -> str | None:
    """Import what ``python *argv`` runs, without running it. Return why its children may not share that, or None."""
    tops = first_party_tops(_ROOT)
    identities: set[str] = set()
    read: set[str] = set()
    importing = True
    environment = type(os.environ)
    read_variable = environment.__getitem__

    def note_variable(mapping, name):
        if name in varies:
            frame = sys._getframe(1)
            while frame.f_globals["__name__"] in {"os", "collections.abc"}:
                frame = frame.f_back
            reader = frame.f_globals["__name__"]
            # pydantic-settings copies the whole environment; which names it uses is checked below.
            if reader.partition(".")[0] != "pydantic_settings":
                read.add(f"{name} in {reader}")
        return read_variable(mapping, name)

    def recorded(function):
        # A module can keep this wrapper (``from uuid import uuid4``); after the import it only passes the call on.
        def call(*args, **kwargs):
            frame = sys._getframe(1) if importing else None
            while frame is not None and frame.f_code.co_name != "<module>":
                frame = frame.f_back
            name = frame.f_globals.get("__name__", "") if frame is not None else ""
            if _is_first_party(name, tops):
                identities.add(name)
            return function(*args, **kwargs)

        return call

    import secrets  # noqa: PLC0415 - patched below for the length of the import
    import uuid  # noqa: PLC0415

    sources = ((os, "getpid"), (os, "urandom"), (uuid, "uuid1"), (uuid, "uuid4"), (secrets, "token_hex"))
    originals = [(owner, name, getattr(owner, name)) for owner, name in sources]
    try:
        environment.__getitem__ = note_variable
        for owner, name, function in originals:
            setattr(owner, name, recorded(function))
        if argv[0] == "-m":
            importlib.import_module(argv[1])
        else:
            runpy.run_path(argv[0], run_name="__warm__")
    finally:
        importing = False
        environment.__getitem__ = read_variable
        for owner, name, function in originals:
            setattr(owner, name, function)
    if argv[0] == "-m":
        # Run as ``__main__`` it executes again, as it would after any import of it.
        sys.modules.pop(argv[1], None)
    if (settings := sys.modules.get("config.settings")) is not None:
        fields = settings.Settings.model_fields
        fields = {*fields, *(str(field.validation_alias).upper() for field in fields.values())}
        read.update(f"{name} in config.settings" for name in varies if name.upper() in fields)
    if read:
        return f"its imports read what differs between them: {sorted(read)}"
    if unknown := identities - _PROCESS_IDENTITIES.keys():
        return f"its imports create a process identity in {sorted(unknown)}"
    if len(os.listdir("/proc/self/task")) != 1:
        return f"its imports start threads: {[thread.name for thread in threading.enumerate()]}"
    return None


def _shared_environment(request: dict) -> dict[str, str]:
    """What children of one warm process must agree on: all but ``varies`` and pytest's note of the running test."""
    own = {"PYTEST_CURRENT_TEST", *request["varies"]}
    return {name: value for name, value in request["env"].items() if name not in own}


def _renew_identities(request: dict) -> None:
    os.environ.clear()
    os.environ.update(request["env"])
    for name, renew in _PROCESS_IDENTITIES.items():
        if (module := sys.modules.get(name)) is not None:
            renew(module)


def _serve_warm(request: dict, control: socket.socket) -> None:
    """Import the request's entry point, report whether children can share it, then fork one per request."""
    _become(request)
    try:
        refusal = _import_entry_point(request["argv"], request["varies"])
    except BaseException as error:  # noqa: BLE001 - the child itself reports an entry point that does not import
        refusal = f"importing it failed: {type(error).__name__}: {error}"
    _send(control, {"refusal": refusal})
    if refusal is not None:
        os._exit(0)
    gc.collect()
    gc.freeze()
    children = _Children()
    retired = False
    while not retired or children.connections:
        waiting = [children.wake, *children.connections.values(), *([] if retired else [control])]
        for ready in select.select(waiting, [], [])[0]:
            if ready is control:
                data, descriptors, _, _ = socket.recv_fds(control, 1, 4)
                if not data:
                    retired = True  # children still running end on their own, or when their client hangs up
                    continue
                connection = socket.socket(fileno=descriptors.pop(0))
                # The server already read the request: it follows on the control connection.
                size = int.from_bytes(control.recv(4, socket.MSG_WAITALL), "big")
                forwarded = json.loads(control.recv(size, socket.MSG_WAITALL))
                children.start(forwarded, connection, descriptors, control.close, _renew_identities)
            elif ready is children.wake:
                children.reap()
            else:
                children.obey(ready)
    os._exit(0)


class _Server:
    def __init__(self, listener: socket.socket, owner: int) -> None:
        self.listener = listener
        self.owner = owner
        self.children = _Children()
        # Control connection of each warm process, or None where one refused; least recently used first.
        self.warm: dict[str, socket.socket | None] = {}
        self.warm_pids: dict[str, int] = {}
        # The requests that wait for a warm process to finish its imports, by its control connection.
        self.importing: dict[socket.socket, tuple[str, int, list[_Request]]] = {}
        self.retired: list[int] = []

    def _abandon(self) -> None:
        """Close, in a fresh fork, what belongs to the server: an inherited pipe or socket would look open for ever."""
        self.listener.close()
        for control in self.warm.values():
            if control is not None:
                control.close()
        for control, (_, _, requests) in self.importing.items():
            control.close()
            for _, connection, descriptors in requests:
                connection.close()
                _close(*descriptors)

    def _start_warm_process(self, key: str, requested: _Request) -> None:
        """Fork a process that does the imports; the server goes on serving others until it reports."""
        request, connection, descriptors = requested
        ours, theirs = socket.socketpair()
        pid = os.fork()
        if pid == 0:
            self.children.leave()
            self._abandon()
            ours.close()
            connection.close()
            _close(self.owner, *descriptors)
            try:
                _serve_warm(request, theirs)
            finally:
                traceback.print_exc()
                os._exit(1)
        theirs.close()
        self.importing[ours] = (key, pid, [requested])

    def _imported(self, control: socket.socket) -> None:
        """A warm process has finished its imports, or refuses: start the children that waited for it."""
        key, pid, requests = self.importing[control]
        with control.makefile("rb") as replies:
            answer = replies.readline()
        refusal = json.loads(answer)["refusal"] if answer else "it crashed"
        if refusal is None:
            self.warm[key] = control
            self.warm_pids[key] = pid
        else:
            print(f"Children of {json.loads(key)[0]} are not started warm: {refusal}", file=sys.stderr, flush=True)
            self.retired.append(pid)
            control.close()
            self.warm[key] = None
        while requests:
            self._start_child(self.warm[key], requests.pop(0))
        del self.importing[control]
        self._retire_idle()

    def _retire_idle(self) -> None:
        while len(self.warm_pids) > _MAX_WARM:
            key = next(key for key in self.warm if key in self.warm_pids)
            control = self.warm.pop(key)
            assert control is not None
            control.close()
            self.retired.append(self.warm_pids.pop(key))

    def _reap(self) -> None:
        self.children.reap()
        self.retired = [pid for pid in self.retired if not os.waitpid(pid, os.WNOHANG)[0]]

    def _accept(self) -> None:
        connection, _ = self.listener.accept()
        try:
            request, descriptors = _receive(connection)
        except (OSError, ValueError):
            connection.close()
            return
        requested = (request, connection, descriptors)
        if not request["warm"]:
            self._start_child(None, requested)
            return
        argv = request["argv"]
        entry = argv[:2] if argv[0] == "-m" else argv[:1]
        key = json.dumps([entry, request["cwd"], request["varies"], sorted(_shared_environment(request).items())])
        waiting = next((requests for importing, _, requests in self.importing.values() if importing == key), None)
        if waiting is not None:
            waiting.append(requested)
        elif key in self.warm:
            self.warm[key] = control = self.warm.pop(key)
            self._start_child(control, requested)
        else:
            self._start_warm_process(key, requested)

    def _start_child(self, control: socket.socket | None, requested: _Request) -> None:
        """Fork the child from the warm process behind ``control``, or from this one."""
        request, connection, descriptors = requested
        if control is None:
            self.children.start(request, connection, descriptors, self._abandon, _become)
            return
        body = json.dumps(request).encode()
        socket.send_fds(control, [b"r"], [connection.fileno(), *descriptors])
        control.sendall(len(body).to_bytes(4, "big") + body)
        connection.close()
        _close(*descriptors)

    def serve(self) -> None:
        while True:
            waiting = [self.owner, self.listener, self.children.wake, *self.children.connections.values()]
            waiting += self.importing
            for ready in select.select(waiting, [], [])[0]:
                if ready is self.owner:
                    self.children.kill()
                    return  # warm processes end once their clients, which died with the run, have hung up
                if ready is self.listener:
                    self._accept()
                elif ready is self.children.wake:
                    self._reap()
                elif ready in self.importing:
                    self._imported(ready)
                else:
                    self.children.obey(ready)


def _preload(names: list[str]) -> None:
    plugin_tops = _pytest_plugin_tops() | {"pytest", "_pytest"}
    tops = first_party_tops(_ROOT)
    for name in fork_safe_preloads(names):
        if name.partition(".")[0] in plugin_tops or _is_first_party(name, tops) or name in sys.modules:
            continue
        # Whatever fails here the child imports itself, if it needs it.
        with contextlib.suppress(BaseException):
            importlib.import_module(name)
    prefix = Path(sys.prefix).resolve()
    leaked = sorted(
        name
        for name, module in sys.modules.items()
        if module is not None
        and name not in _OWN_MODULES
        and (_is_first_party(name, tops) or _loaded_from_checkout(module, _ROOT, prefix))
    )
    if leaked:
        raise RuntimeError(f"Preloading third-party modules imported first-party modules: {leaked[:10]}")
    threads = [thread.name for thread in threading.enumerate() if thread is not threading.main_thread()]
    if threads:
        raise RuntimeError(f"Preloading third-party modules started threads every fork would copy: {threads}")
    # Children collect garbage without walking, and so copying, every object they inherited.
    gc.collect()
    gc.freeze()


def main() -> None:
    directory, owner = Path(sys.argv[2]), os.pidfd_open(int(sys.argv[3]))
    server = os.getpid()
    gc.set_threshold(20_000, 10, 10)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        _preload(json.loads((directory / "preload.json").read_text()))
    except BaseException:
        (directory / "failed").touch()  # whoever waits for the socket reports this process's log
        raise
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(directory / "starting"))
    listener.listen(128)
    os.rename(directory / "starting", directory / "socket")  # appears only once it accepts connections
    try:
        _Server(listener, owner).serve()
    finally:
        if os.getpid() == server:
            shutil.rmtree(directory, ignore_errors=True)


if __name__ == "__main__":
    main()
