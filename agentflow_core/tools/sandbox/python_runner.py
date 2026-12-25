"""Bundle the Pyodide runner (``sandbox/pyodide/runner.ts``) for SugarBun.

SugarBun bundles only source files under one project root and treats Node built-in imports as errors in the
project's own files but as warnings in its dependencies. Pyodide's loader carries Node code paths that never run
here, so the two Pyodide JavaScript modules are staged as the ``pyodide`` dependency of a private project that holds
the runner. Everything else Pyodide needs (the interpreter, the standard library, the wheels) is read from the
verified asset directory at run time.
"""

from __future__ import annotations

import atexit
import json
from pathlib import Path
import shutil
import tempfile
import threading

from agentflow_core.core_paths import SANDBOX_ROOT
from agentflow_core.tools.sandbox.sugarbun_sdk import import_sugarbun

_RUNNER_DIR = SANDBOX_ROOT / "pyodide"
_RUNNER_SOURCES = ("runner.ts", "shim.ts")
_PYODIDE_MODULES = ("pyodide.mjs", "pyodide.asm.mjs")
# allow[ASYNC-3/module-global-state:locked-bounded-cache]: written under _BUNDLE_LOCK; one entry per Pyodide asset dir
_BUNDLES: dict[str, str] = {}
_BUNDLE_LOCK = threading.Lock()


def python_runner_sources() -> tuple[Path, ...]:
    """The runner's source files, which ship with the package."""
    return tuple(_RUNNER_DIR / name for name in _RUNNER_SOURCES)


def python_runner_bundle_path(pyodide_dir: str) -> str:
    """Return the runner bundled against ``pyodide_dir``'s Pyodide modules; bundled once per process."""
    with _BUNDLE_LOCK:
        cached = _BUNDLES.get(pyodide_dir)
        if cached is not None:
            return cached
        sugarbun = import_sugarbun()
        project = Path(tempfile.mkdtemp(prefix="agentflow-python-runner-")).resolve()
        atexit.register(shutil.rmtree, project, ignore_errors=True)
        (project / "package.json").write_text(json.dumps({"private": True, "type": "module"}), encoding="utf-8")
        for source in python_runner_sources():
            shutil.copyfile(source, project / source.name)
        package = project / "node_modules" / "pyodide"
        package.mkdir(parents=True)
        exports = {".": "./pyodide.mjs", "./pyodide.asm.mjs": "./pyodide.asm.mjs"}
        (package / "package.json").write_text(
            json.dumps({"name": "pyodide", "type": "module", "exports": exports}), encoding="utf-8"
        )
        for name in _PYODIDE_MODULES:
            shutil.copyfile(Path(pyodide_dir) / name, package / name)
        bundle_path = project / "runner.sugar"
        bundle_path.write_bytes(sugarbun.bundle(project / "runner.ts", toolkit=False).bytes)
        _BUNDLES[pyodide_dir] = str(bundle_path)
        return _BUNDLES[pyodide_dir]


__all__ = ["python_runner_bundle_path", "python_runner_sources"]
