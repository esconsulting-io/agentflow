"""Fork server for ``scripts/mutation_gate.py``. Not run by hand.

Run as ``python scripts/mutation_forkserver.py <checkout>`` with JSON requests on stdin, one per line; every reply
is one JSON line on stdout.

Why fork: the gate runs about 125 pytest processes and a catalog sync for every database suite. A fresh interpreter
spends most of its startup importing third-party packages (litellm, SQLAlchemy, FastAPI ...), while the suite itself
takes a second or two. This server imports those packages once and forks a child per command, so each child starts
with no AgentFlow module loaded, exactly like a fresh interpreter, but without paying for third-party imports again.
``scripts/cold_import_worker.py`` uses the same technique for the import-cycle check; this server reuses its
first-party detection.

Requests (``id`` is chosen by the gate and echoed in every reply):

``{"op": "run", "id", "argv", "cwd", "env", "log"}``
    Fork a child that behaves like ``python *argv`` started in ``cwd`` with environment ``env``, its stdout and
    stderr in the file ``log``. Replies ``{"id", "pid"}`` after the fork and ``{"id", "status"}`` when the child has
    exited, where ``status`` follows ``subprocess.Popen.returncode`` (negative for a signal). The child leads its own
    session; once it exits, every process left in that session is killed before it is reaped, as
    ``mutation_gate._execute`` did for a ``Popen`` suite.
``{"op": "discover", "id", "cwd", "env", "log", "out", "args"}``
    Like ``run``, but the child collects the pytest ``args`` (``--collect-only``) and writes to ``out`` the
    third-party modules that collection imported and the environment changes the suite's conftest made.
``{"op": "preload", "id", "modules", "environ"}``
    Apply the ``environ`` changes, then import the third-party ``modules`` in this process. Replies ``{"id",
    "loaded", "seconds"}``, or ``{"id", "error"}`` when a first-party module came along or a thread was started:
    every later child would inherit it.

On end of input the server kills every running child and exits.

What a child shares with the server and a fresh interpreter would not: the hash seed (``PYTHONHASHSEED``), and the
third-party modules themselves. The child re-seeds ``random`` (and NumPy's legacy global generator) from the OS so
concurrent children do not draw the same names, resets ``tempfile``'s cached directory, sets import roots and
``sys.pycache_prefix`` from its own environment and forgets every cached path finder. The gate only sends a request
whose ``PYTHON*`` startup variables match the server's, apart from ``PYTHONPATH`` and ``PYTHONPYCACHEPREFIX``,
which the child applies itself. pytest marks the modules of every pytest-plugin distribution for assertion
rewriting when it starts; those that a preloaded library needs anyway (anyio, langsmith) are already imported by
then, so pytest warns that it cannot rewrite them and only assertion messages raised inside them lose detail.
"""

from __future__ import annotations

import atexit
import builtins
import contextlib
import gc
import importlib
import importlib.metadata
import json
import os
from pathlib import Path
import random
import runpy
import select
import signal
import sys
import tempfile
import threading
import time
import traceback
import types

# The script directory supplies these helpers. Exclude it from the lookup roots used by test commands.
from cold_import_worker import (  # noqa: E402
    _is_first_party,
    _loaded_from_checkout,
    first_party_tops,
    fork_safe_preloads,
    use_import_roots,
)

# ``mutation_forkserver`` is this module when scripts/local_tests/server.py imports it instead of running it.
_HELPERS = frozenset({"__main__", "__mp_main__", "cold_import_worker", "mutation_forkserver"})
# Children put the entry Python itself would put first, then their PYTHONPATH, in front of this search path.
_BASE_PATH = sys.path[1:]
# Preloading must also exclude scripts, even before the first child gets its own checkout.
use_import_roots(_BASE_PATH)


def _pytest_plugin_tops() -> frozenset[str]:
    """Top-level packages of every distribution that registers a pytest plugin.

    pytest rewrites assertions in these on import. Loading one here would make pytest warn and skip the rewrite in
    every child, so they are never preloaded by name; a preloaded library may still import them itself.
    """
    tops = set()
    for distribution in importlib.metadata.distributions():
        if any(entry.group == "pytest11" for entry in distribution.entry_points):
            for file in distribution.files or ():
                top = file.parts[0].removesuffix(".py")
                if top.isidentifier():
                    tops.add(top)
    return frozenset(tops)


def _apply_environ(changes: dict[str, str | None]) -> None:
    for key, value in changes.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def _enter_child(request: dict, proto: int) -> None:
    """Turn this fresh fork into the process ``request`` describes, short of running its command."""
    os.setsid()
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    os.close(proto)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    log = os.open(request["log"], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.dup2(log, 1)
    os.dup2(log, 2)
    os.close(log)
    os.chdir(request["cwd"])
    _reset_interpreter(request["env"], request.get("argv") or ["-c", ""])


def _reset_interpreter(environment: dict[str, str], argv: list[str]) -> list[str]:
    """Give this fork what a new interpreter running ``python *argv`` here would not share with another process."""
    os.environ.clear()
    os.environ.update(environment)
    entry = {"-c": "", "-m": os.getcwd()}.get(argv[0])
    if entry is None:
        entry = str(Path(argv[0]).resolve().parent)
    pythonpath = [path for path in os.environ.get("PYTHONPATH", "").split(os.pathsep) if path]
    roots = [entry, *pythonpath, *_BASE_PATH]
    use_import_roots(roots)
    sys.pycache_prefix = os.environ.get("PYTHONPYCACHEPREFIX") or None
    sys.path_importer_cache.clear()
    importlib.invalidate_caches()
    tempfile.tempdir = None
    _reseed()
    return roots


def _reseed() -> None:
    random.seed()
    if (numpy_random := sys.modules.get("numpy.random")) is not None:
        numpy_random.seed()


def _run_command(argv: list[str]) -> int:
    """Run ``python *argv`` in this process and return the exit status the interpreter would report."""
    try:
        match argv:
            case ["-c", code, *rest]:
                sys.argv = ["-c", *rest]
                main = types.ModuleType("__main__")
                main.__builtins__ = builtins
                sys.modules["__main__"] = main
                exec(compile(code, "<string>", "exec"), main.__dict__)  # noqa: S102 - the gate's own -c command
            case ["-m", module, *rest]:
                sys.argv = [module, *rest]
                runpy.run_module(module, run_name="__main__", alter_sys=True)
            case [script, *rest]:
                sys.argv = [script, *rest]
                runpy.run_path(script, run_name="__main__")
    except SystemExit as exit_:
        code = exit_.code
        if code is None:
            return 0
        if isinstance(code, int):
            return code
        print(code, file=sys.stderr)
        return 1
    except BaseException:  # noqa: BLE001 - report it as the interpreter would
        traceback.print_exc()
        return 1
    return 0


def _exit(code: int) -> None:
    """Shut down as the interpreter would, short of deallocating every module.

    Interpreter shutdown joins non-daemon threads, runs ``atexit`` callbacks and flushes the standard streams, then
    deallocates every module. A forked child inherits the server's preloaded heap, and deallocating it writes to, and
    so copies, every inherited page: seconds per suite. No test observes that last step.
    """
    with contextlib.suppress(BaseException):
        threading._shutdown()  # type: ignore[attr-defined] - the interpreter's own shutdown step
    atexit._run_exitfuncs()
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(BaseException):
            stream.flush()
    os._exit(code & 0xFF)


def _discover(request: dict) -> int:
    """Collect ``args`` and report the third-party modules and environment changes collection produced."""
    import pytest  # noqa: PLC0415 - imported by the child that collects, never by the server

    root = Path.cwd().resolve()
    tops = first_party_tops(root)
    before = dict(os.environ)
    code = pytest.main(["--collect-only", "-q", *request["args"]])
    environ = {key: value for key, value in os.environ.items() if before.get(key) != value}
    environ.update({key: None for key in before if key not in os.environ})
    prefix = Path(sys.prefix).resolve()
    modules = [
        name
        for name, module in list(sys.modules.items())
        if module is not None
        and name not in _HELPERS
        and not _is_first_party(name, tops)
        and not _loaded_from_checkout(module, root, prefix)
    ]
    Path(request["out"]).write_text(json.dumps({"modules": modules, "environ": environ}))
    return int(code)


def _preload(request: dict, root: Path) -> dict:
    started = time.monotonic()
    _apply_environ(request["environ"])
    plugin_tops = _pytest_plugin_tops()
    loaded = 0
    for name in fork_safe_preloads(request["modules"]):
        if name.partition(".")[0] in plugin_tops or name in sys.modules:
            continue
        try:
            importlib.import_module(name)
        except BaseException:  # noqa: BLE001, S112 - a child imports it itself if it is really needed
            continue
        loaded += 1
    tops = first_party_tops(root)
    prefix = Path(sys.prefix).resolve()
    leaked = sorted(
        name
        for name, module in sys.modules.items()
        if name not in _HELPERS
        and module is not None
        and (_is_first_party(name, tops) or _loaded_from_checkout(module, root, prefix))
    )
    if leaked:
        return {"error": f"preloading third-party modules imported first-party modules: {leaked[:10]}"}
    threads = [thread.name for thread in threading.enumerate() if thread is not threading.main_thread()]
    if threads:
        return {"error": f"preloading third-party modules started threads every fork would copy: {threads}"}
    # Children collect garbage without walking, and so copying, every object they inherited.
    gc.collect()
    gc.freeze()
    return {"loaded": loaded, "seconds": round(time.monotonic() - started, 3)}


def _reap(running: dict[int, str], reply) -> None:
    for pid, request_id in list(running.items()):
        if hasattr(os, "waitid"):
            # Kill what the child left in its session while the child, as a zombie, still holds the group id.
            if os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
                continue
            with contextlib.suppress(ProcessLookupError):
                os.killpg(pid, signal.SIGKILL)
            _, status = os.waitpid(pid, 0)
        else:
            # macOS has no waitid; the group id stays valid while any member is left.
            reaped, status = os.waitpid(pid, os.WNOHANG)
            if not reaped:
                continue
            with contextlib.suppress(ProcessLookupError):
                os.killpg(pid, signal.SIGKILL)
        del running[pid]
        reply({"id": request_id, "status": os.waitstatus_to_exitcode(status)})


def serve(root: Path) -> None:
    # Inherited by every child. CPython's default of 700 collects so often that it cost the gate at least 5% of its CPU.
    gc.set_threshold(20_000, 10, 10)
    proto = os.dup(1)
    os.dup2(2, 1)
    signal.signal(signal.SIGINT, signal.SIG_IGN)

    def reply(message: dict) -> None:
        os.write(proto, (json.dumps(message) + "\n").encode())

    running: dict[int, str] = {}
    pending = b""
    try:
        while True:
            readable, _, _ = select.select([0], [], [], 0.05 if running else 1.0)
            if readable:
                chunk = os.read(0, 1 << 20)
                if not chunk:
                    return
                pending += chunk
                *lines, pending = pending.split(b"\n")
                for line in lines:
                    request = json.loads(line)
                    if request["op"] == "preload":
                        reply({"id": request["id"], **_preload(request, root)})
                        continue
                    sys.stdout.flush()
                    sys.stderr.flush()
                    pid = os.fork()
                    if pid == 0:
                        _enter_child(request, proto)
                        if request["op"] == "discover":
                            _exit(_discover(request))
                        _exit(_run_command(request["argv"]))
                    running[pid] = request["id"]
                    reply({"id": request["id"], "pid": pid})
            _reap(running, reply)
    finally:
        if os.getpid() == _SERVER_PID:
            for pid in running:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(pid, signal.SIGKILL)
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            for pid in running:
                with contextlib.suppress(ChildProcessError):
                    os.waitpid(pid, 0)


_SERVER_PID = os.getpid()

if __name__ == "__main__":
    serve(Path(sys.argv[1]).resolve())
