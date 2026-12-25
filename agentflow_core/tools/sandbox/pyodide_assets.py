"""Locate and verify the vendored Pyodide runtime used by the Python analysis sandbox."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import threading

from agentflow_core.config.settings import settings
from agentflow_core.core_paths import SANDBOX_ROOT

_DEFAULT_PYODIDE_DIR = "/opt/agentflow/pyodide"
_MANIFEST_PATH = SANDBOX_ROOT / "pyodide" / "assets.json"
# allow[ASYNC-3/module-global-state:locked-bounded-cache]: under _VERIFY_LOCK; one entry per configured dir
_VERIFIED_DIRS: set[str] = set()
_VERIFY_LOCK = threading.Lock()


class PyodideAssetError(RuntimeError):
    """The Pyodide asset directory is missing or does not match the pinned manifest."""


def resolve_pyodide_dir() -> str:
    configured = settings.AGENTFLOW_PYODIDE_DIR
    return os.path.realpath(_DEFAULT_PYODIDE_DIR if configured is None else configured)


def _expected_files() -> dict[str, str]:
    manifest = json.loads(_MANIFEST_PATH.read_text(encoding="utf-8"))
    return {name: spec["sha256"] for name, spec in manifest["files"].items()}


def require_pyodide_dir() -> str:
    """Return the asset directory after checking it holds exactly the manifest's files with matching sha256.

    The directory is the only path a Python sandbox worker may read, so extra files are rejected as well as
    missing or altered ones. A directory is verified once per process.
    """
    pyodide_dir = resolve_pyodide_dir()
    with _VERIFY_LOCK:
        if pyodide_dir in _VERIFIED_DIRS:
            return pyodide_dir
        if not os.path.isdir(pyodide_dir):
            raise PyodideAssetError(
                f"Pyodide assets not found at {pyodide_dir!r}. Run scripts/fetch_pyodide_assets.py and set "
                "AGENTFLOW_PYODIDE_DIR to its destination."
            )
        expected = _expected_files()
        present = set(os.listdir(pyodide_dir))
        if present != set(expected):
            raise PyodideAssetError(
                f"Pyodide asset directory {pyodide_dir!r} does not match the pinned manifest: "
                f"missing {sorted(set(expected) - present)}, unexpected {sorted(present - set(expected))}"
            )
        for name, sha256 in expected.items():
            digest = hashlib.sha256(Path(pyodide_dir, name).read_bytes()).hexdigest()
            if digest != sha256:
                raise PyodideAssetError(f"Pyodide asset {name!r} failed its integrity check: expected {sha256}")
        _VERIFIED_DIRS.add(pyodide_dir)
    return pyodide_dir


def pyodide_assets_available() -> bool:
    """Return whether the configured asset directory exists and verifies."""
    try:
        require_pyodide_dir()
    except PyodideAssetError:
        return False
    return True


__all__ = ["PyodideAssetError", "pyodide_assets_available", "require_pyodide_dir", "resolve_pyodide_dir"]
