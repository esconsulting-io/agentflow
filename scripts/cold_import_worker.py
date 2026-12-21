"""Cold-import worker for ``scripts/check_cold_imports.py`` (rulebook LAYER-2). Not run by hand.

Run as ``python -I scripts/cold_import_worker.py <checkout>`` with ``{"modules": [...], "jobs": n}`` on stdin. For each
module it forks a child that imports only that module and reports success or the error tail as one JSON line on
stdout. It starts them in the given order and keeps ``jobs`` of them running.

Why fork: a fresh interpreter per module costs ~4 s, almost all of it third-party imports (litellm, SQLAlchemy,
FastAPI ...), which makes every-module coverage ~50 CPU-minutes. Import order only matters among first-party modules
(third-party packages never import ours), so the worker first imports the third-party modules that ``main`` pulls in,
proves no first-party module came along, and forks from there. Each child still starts with no first-party module
loaded, which is exactly the state a fresh interpreter importing that module would be in. A child never forks another
module's child, so no module sees what another one imported.

Every child proves the checkout supplied each first-party module it loaded. An editable install of another tree adds
a ``__editable__`` finder to ``sys.meta_path`` (and a path hook for namespace packages) that ``-I`` does not disable,
so the worker removes those before anything is imported.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
import contextlib
import gc
import importlib
from importlib.machinery import PathFinder
import json
import os
from pathlib import Path
import select
import signal
import sys
import time
import traceback

_TIMEOUT_SECONDS = 300
_EDITABLE_MARK = "__editable__"
_MAIN_ALIASES = frozenset({"__main__", "__mp_main__"})  # this script, as run and as multiprocessing aliases it
# Third-party packages whose import starts native background threads. The worker forks once per module, and a fork
# taken while such a thread holds a lock deadlocks: ddtrace's native runtime registers a pthread_atfork handler that
# waits for its tokio workers, and on macOS a tokio worker can be blocked in getaddrinfo on the mDNS lock that another
# atfork handler already took, so os.fork() never returns. The worker then sits for hours (its timeout scales with the
# module count). Children import these packages themselves, after the fork, so coverage is unchanged.
_FORK_UNSAFE_PRELOADS = frozenset({"ddtrace"})


class _IsolatedPathFinder(PathFinder):
    """Resolve top-level imports in the selected checkout, including paths added later by tests."""

    roots: list[str]
    inherited: Counter[str]

    @classmethod
    def find_spec(cls, fullname, path=None, target=None):
        if path is None:
            # The server inherits scripts/ for its own helpers, then excludes it from roots.
            # A test can explicitly prepend the same directory to import a script.
            added = Counter(sys.path) - cls.inherited
            path = [*added, *cls.roots]
        return super().find_spec(fullname, path, target)


def use_import_roots(roots: list[str]) -> None:
    """A forked test controller may itself fork workers with different roots."""
    if _IsolatedPathFinder not in sys.meta_path:
        _IsolatedPathFinder.inherited = Counter(sys.path)
        sys.meta_path[sys.meta_path.index(PathFinder)] = _IsolatedPathFinder
    _IsolatedPathFinder.roots = roots


def strip_editable_installs() -> list[str]:
    """Remove setuptools editable finders and path hooks; return what was removed."""
    removed: list[str] = []
    for finder in list(sys.meta_path):
        owner = getattr(finder, "__module__", "") or type(finder).__module__
        if _EDITABLE_MARK in owner:
            sys.meta_path.remove(finder)
            removed.append(f"meta_path:{owner}")
    for hook in list(sys.path_hooks):
        owner = getattr(hook, "__module__", "") or ""
        if _EDITABLE_MARK in owner or _EDITABLE_MARK in getattr(hook, "__qualname__", ""):
            sys.path_hooks.remove(hook)
            removed.append(f"path_hook:{owner}")
    sys.path_importer_cache.clear()
    importlib.invalidate_caches()
    return removed


def first_party_tops(root: Path) -> frozenset[str]:
    """Top-level names the checkout itself provides (packages, namespace directories and modules)."""
    names = set()
    for entry in root.iterdir():
        stem = entry.stem if entry.suffix == ".py" else entry.name
        if (entry.is_dir() or entry.suffix == ".py") and stem.isidentifier() and not stem.startswith("."):
            names.add(stem)
    return frozenset(names)


def _is_first_party(name: str, tops: frozenset[str]) -> bool:
    return name.partition(".")[0] in tops


def _locations(module) -> list[str]:
    file = getattr(module, "__file__", None)
    if file:
        return [file]
    return [str(entry) for entry in getattr(module, "__path__", ()) or ()]


def foreign_first_party(root: Path, tops: frozenset[str]) -> list[str]:
    """First-party modules in ``sys.modules`` that were loaded from outside the checkout."""
    foreign = []
    inside = f"{root}{os.sep}"
    for name, module in list(sys.modules.items()):
        if module is None or not _is_first_party(name, tops):
            continue
        for location in _locations(module):
            resolved = os.path.realpath(location)  # runs for every module of every child: pathlib takes twice as long
            if resolved != str(root) and not resolved.startswith(inside):
                foreign.append(f"{name} imported from {resolved}, outside the checkout {root}")
                break
    return foreign


def _child(module: str, root: Path, tops: frozenset[str], write_fd: int) -> None:
    signal.alarm(_TIMEOUT_SECONDS)
    try:
        imported = importlib.import_module(module)
        problems = foreign_first_party(root, tops)
        if not _is_first_party(module, tops):
            locations = ", ".join(_locations(imported)) or "no file"
            problems.append(f"{module} imported from {locations}, outside the checkout {root}")
        message = "\n".join(problems)
    except BaseException:  # noqa: BLE001 — report every failure, including SystemExit from module bodies
        message = "".join(traceback.format_exc().strip().splitlines(keepends=True)[-6:])
    os.write(write_fd, message.encode("utf-8", "replace"))
    os._exit(1 if message else 0)


def _outcome(message: str, status: int) -> str | None:
    """Why a child that ended with ``status`` failed, or None."""
    if os.WIFSIGNALED(status):
        signal_number = os.WTERMSIG(status)
        timed_out = signal_number == signal.SIGALRM
        reason = f"timed out after {_TIMEOUT_SECONDS}s" if timed_out else f"killed by signal {signal_number}"
        return f"{reason}\n{message}".strip()
    if os.WEXITSTATUS(status) != 0:
        return message or f"exited with status {os.WEXITSTATUS(status)}"
    return None


def cold_imports(modules: list[str], jobs: int, root: Path, tops: frozenset[str]) -> Iterator[tuple[str, str | None]]:
    """Import each module in its own fork of this process, ``jobs`` at a time; yield each outcome as it ends."""
    waiting = iter(modules)
    running: dict[int, tuple[str, int, list[bytes]]] = {}
    while True:
        while len(running) < jobs and (module := next(waiting, None)) is not None:
            read_fd, write_fd = os.pipe()
            pid = os.fork()
            if pid == 0:
                os.close(read_fd)
                _child(module, root, tops, write_fd)
            os.close(write_fd)
            running[read_fd] = (module, pid, [])
        if not running:
            return
        for read_fd in select.select(list(running), [], [])[0]:
            module, pid, chunks = running[read_fd]
            if chunk := os.read(read_fd, 65536):
                chunks.append(chunk)
                continue
            os.close(read_fd)
            del running[read_fd]
            _, status = os.waitpid(pid, 0)
            yield module, _outcome(b"".join(chunks).decode("utf-8", "replace").strip(), status)


def _loaded_from_checkout(module, root: Path, prefix: Path) -> bool:
    for location in _locations(module):
        resolved = Path(location).resolve()
        if root in resolved.parents and prefix not in resolved.parents:
            return True
    return False


def third_party_lookups(tops: frozenset[str], probe: str) -> Iterator[str]:
    """Names of the modules outside the checkout that importing ``probe`` looks up, as a throwaway fork reaches them.

    The caller can import each one while the fork goes on. Modules executed from checkout files under another name
    (prompt discovery loads ``PROMPT.py`` files as ``_prompts.<name>``) are never looked up, so never named.
    """
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)

        class Recorder:
            def find_spec(self, name: str, path=None, target=None):  # noqa: ANN001, ARG002 - importlib's protocol
                if not _is_first_party(name, tops):
                    os.write(write_fd, f"{name}\n".encode())
                return None

        sys.meta_path.insert(0, Recorder())
        # Whatever loaded before a failure still preloads; the per-module children report the failure itself.
        with contextlib.suppress(BaseException):
            importlib.import_module(probe)
        os._exit(0)
    os.close(write_fd)
    with os.fdopen(read_fd) as names:
        for line in names:
            yield line.rstrip("\n")
    os.waitpid(pid, 0)


def fork_safe_preloads(names: list[str]) -> list[str]:
    """``names`` without the packages that must not be loaded in the process the worker forks from."""
    return [name for name in names if name.partition(".")[0] not in _FORK_UNSAFE_PRELOADS]


def main(argv: list[str]) -> int:
    root = Path(argv[1]).resolve()
    started = time.monotonic()
    removed = strip_editable_installs()
    use_import_roots([str(root), *(entry for entry in sys.path if _EDITABLE_MARK not in entry)])
    tops = first_party_tops(root)
    for name in third_party_lookups(tops, "main"):
        if fork_safe_preloads([name]):
            # Whatever fails here the child imports itself, if it needs it.
            with contextlib.suppress(BaseException):
                importlib.import_module(name)
    prefix = Path(sys.prefix).resolve()
    leaked = sorted(
        name
        for name, module in sys.modules.items()
        if name not in _MAIN_ALIASES
        and module is not None
        and (_is_first_party(name, tops) or _loaded_from_checkout(module, root, prefix))
    )
    if leaked:
        print(json.dumps({"fatal": f"preloading third-party modules imported first-party modules: {leaked[:10]}"}))
        return 1
    # A collection in a child would otherwise walk, and so copy, the whole heap it inherited.
    gc.collect()
    gc.freeze()
    print(json.dumps({"removed": removed, "preload_seconds": round(time.monotonic() - started, 1)}), flush=True)
    # Read last: the caller works out what to import while the packages load.
    request = json.load(sys.stdin)
    for module, error in cold_imports(request["modules"], request["jobs"], root, tops):
        print(json.dumps({"module": module, "error": error}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
