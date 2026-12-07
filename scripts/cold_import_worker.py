"""Cold-import worker for ``scripts/check_cold_imports.py`` (rulebook LAYER-2). Not run by hand.

Run as ``python -I scripts/cold_import_worker.py <checkout>`` with ``{"modules": [...]}`` on stdin. For each module it
forks a child that imports only that module and reports success or the error tail as one JSON line on stdout.

Why fork: a fresh interpreter per module costs ~4 s, almost all of it third-party imports (litellm, SQLAlchemy,
FastAPI ...), which makes every-module coverage ~50 CPU-minutes. Import order only matters among first-party modules
(third-party packages never import ours), so the worker first imports the third-party modules that ``main`` pulls in,
proves no first-party module came along, and forks from there. Each child still starts with no first-party module
loaded, which is exactly the state a fresh interpreter importing that module would be in.

Every child proves the checkout supplied each first-party module it loaded. An editable install of another tree adds
a ``__editable__`` finder to ``sys.meta_path`` (and a path hook for namespace packages) that ``-I`` does not disable,
so the worker removes those before anything is imported.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import os
from pathlib import Path
import signal
import sys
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


def strip_editable_installs() -> list[str]:
    """Remove setuptools editable finders, path hooks and placeholders; return what was removed."""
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
    for entry in list(sys.path):
        if _EDITABLE_MARK in entry:
            sys.path.remove(entry)
            removed.append(f"path:{entry}")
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
    for name, module in list(sys.modules.items()):
        if module is None or not _is_first_party(name, tops):
            continue
        for location in _locations(module):
            resolved = Path(location).resolve()
            if resolved != root and root not in resolved.parents:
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


def cold_import_in_fork(module: str, root: Path, tops: frozenset[str]) -> str | None:
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        _child(module, root, tops, write_fd)
    os.close(write_fd)
    chunks = []
    while chunk := os.read(read_fd, 65536):
        chunks.append(chunk)
    os.close(read_fd)
    _, status = os.waitpid(pid, 0)
    message = b"".join(chunks).decode("utf-8", "replace").strip()
    if os.WIFSIGNALED(status):
        signal_number = os.WTERMSIG(status)
        timed_out = signal_number == signal.SIGALRM
        reason = f"timed out after {_TIMEOUT_SECONDS}s" if timed_out else f"killed by signal {signal_number}"
        return f"{reason}\n{message}".strip()
    if os.WEXITSTATUS(status) != 0:
        return message or f"exited with status {os.WEXITSTATUS(status)}"
    return None


def _loaded_from_checkout(module, root: Path, prefix: Path) -> bool:
    for location in _locations(module):
        resolved = Path(location).resolve()
        if root in resolved.parents and prefix not in resolved.parents:
            return True
    return False


def third_party_preload(root: Path, tops: frozenset[str], probe: str) -> list[str]:
    """Names of the non-first-party modules that importing ``probe`` loads, found in a throwaway fork.

    Modules executed from checkout files under another name (prompt discovery loads ``PROMPT.py`` files as
    ``_prompts.<name>``) are first-party code and are never preloaded; the virtualenv may live inside the checkout.
    """
    prefix = Path(sys.prefix).resolve()
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        # Whatever loaded before a failure still preloads; the per-module children report the failure itself.
        with contextlib.suppress(BaseException):
            importlib.import_module(probe)
        names = [
            name
            for name, module in list(sys.modules.items())
            if module is not None
            and not _is_first_party(name, tops)
            and not _loaded_from_checkout(module, root, prefix)
        ]
        os.write(write_fd, json.dumps(names).encode())
        os._exit(0)
    os.close(write_fd)
    chunks = []
    while chunk := os.read(read_fd, 65536):
        chunks.append(chunk)
    os.close(read_fd)
    os.waitpid(pid, 0)
    return json.loads(b"".join(chunks) or b"[]")


def fork_safe_preloads(names: list[str]) -> list[str]:
    """``names`` without the packages that must not be loaded in the process the worker forks from."""
    return [name for name in names if name.partition(".")[0] not in _FORK_UNSAFE_PRELOADS]


def main(argv: list[str]) -> int:
    root = Path(argv[1]).resolve()
    request = json.load(sys.stdin)
    removed = strip_editable_installs()
    sys.path.insert(0, str(root))
    tops = first_party_tops(root)
    for name in fork_safe_preloads(third_party_preload(root, tops, request.get("probe", "main"))):
        try:
            importlib.import_module(name)
        except BaseException:  # noqa: BLE001, S112 — the child imports it itself if it is really needed
            continue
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
    print(json.dumps({"removed": removed}), flush=True)
    for module in request["modules"]:
        print(json.dumps({"module": module, "error": cold_import_in_fork(module, root, tops)}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
