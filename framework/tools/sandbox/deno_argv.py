"""Build argv for Deno sandbox worker processes."""

from __future__ import annotations

import os
import shutil
from typing import Sequence

from config.settings import settings
from framework.tools.sandbox.bundle import sandbox_bundle_config_path
from framework.tools.sandbox.import_policy import sandbox_import_restriction_flags
from framework.tools.sandbox.worker_launcher import FRAME_FD

_DEFAULT_DENO_PATH = "/opt/agentflow/bin/deno"
_DEFAULT_RUNNER_ENTRY = "/opt/agentflow/runner/main.bundle.js"


def resolve_deno_path() -> str:
    configured = settings.AGENTFLOW_DENO_PATH
    if configured:
        return configured
    return shutil.which("deno") or _DEFAULT_DENO_PATH


def require_deno_executable() -> str:
    """Return the configured Deno binary path after verifying it exists on disk."""
    deno_path = resolve_deno_path()
    if not os.path.isfile(deno_path):
        raise FileNotFoundError(
            f"Deno executable not found at {deno_path!r}. Set AGENTFLOW_DENO_PATH to the bundled Deno binary."
        )
    return deno_path


def deno_executable_ready() -> bool:
    """Return whether ``resolve_deno_path()`` points at an on-disk Deno binary."""
    return os.path.isfile(resolve_deno_path())


def resolve_runner_entry() -> str:
    configured = settings.AGENTFLOW_SANDBOX_RUNNER_ENTRY
    if configured:
        return configured
    if os.path.isfile(_DEFAULT_RUNNER_ENTRY):
        return _DEFAULT_RUNNER_ENTRY
    raw = "/opt/agentflow/runner/main.ts"
    if os.path.isfile(raw):
        return raw
    repo_runner = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "..", "sandbox", "agentflow-sandbox", "main.ts")
    )
    return repo_runner if os.path.isfile(repo_runner) else _DEFAULT_RUNNER_ENTRY


def _permission_argv(*, readable_dir: str) -> list[str]:
    """``deno run`` prefix that denies every capability except reading ``readable_dir``.

    The one write grant is the RPC frame pipe: the runner opens it, then revokes all write permission before it
    loads any user code (``sandbox/agentflow-sandbox/main.ts``).
    """
    return [
        resolve_deno_path(),
        "run",
        "--no-prompt",
        "--deny-read",
        f"--allow-read={readable_dir}",
        f"--allow-write=/dev/fd/{FRAME_FD}",
        "--deny-run",
        "--deny-env",
        "--deny-sys",
        "--deny-ffi",
        *sandbox_import_restriction_flags(),
        "--v8-flags=--max-old-space-size=128",
    ]


def build_deno_run_argv(
    *,
    bundle_dir: str,
    network_allowlist: Sequence[str],  # noqa: ARG001 - retained caller contract; host bridge enforces it
) -> list[str]:
    """Build the ``deno run`` argv for a tool worker daemon; ``network_allowlist`` holds validated hostnames."""
    argv = _permission_argv(readable_dir=bundle_dir)
    # All HTTP is mediated by the host, including connect-time public-IP checks.
    argv.append("--deny-net")
    bundle_config = sandbox_bundle_config_path(bundle_dir)
    if bundle_config is not None:
        argv.extend(["--config", bundle_config])
    argv.append(resolve_runner_entry())
    argv.extend(["--bundle-dir", bundle_dir])
    return argv


def build_deno_python_argv(*, pyodide_dir: str, memory_limit_bytes: int) -> list[str]:
    """Build the ``deno run`` argv for a Python analysis daemon.

    The worker may read only the verified Pyodide asset directory and has no network access.
    """
    return [
        *_permission_argv(readable_dir=pyodide_dir),
        "--deny-net",
        resolve_runner_entry(),
        "--python-pyodide-dir",
        pyodide_dir,
        "--python-memory-limit-bytes",
        str(memory_limit_bytes),
    ]


__all__ = [
    "build_deno_python_argv",
    "build_deno_run_argv",
    "deno_executable_ready",
    "require_deno_executable",
    "resolve_deno_path",
    "resolve_runner_entry",
]
