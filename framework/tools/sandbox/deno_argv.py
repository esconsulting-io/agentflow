"""Build argv for Deno sandbox worker processes."""

from __future__ import annotations

import os
import shutil
from typing import Sequence

from framework.tools.sandbox.import_policy import sandbox_import_restriction_flags

_DEFAULT_DENO_PATH = "/opt/agentflow/bin/deno"
_DEFAULT_RUNNER_ENTRY = "/opt/agentflow/runner/main.bundle.js"


def resolve_deno_path() -> str:
    configured = os.getenv("AGENTFLOW_DENO_PATH", "").strip()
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
    configured = os.getenv("AGENTFLOW_SANDBOX_RUNNER_ENTRY", "").strip()
    if configured:
        return configured
    bundled = "/opt/agentflow/runner/main.bundle.js"
    if os.path.isfile(bundled):
        return bundled
    raw = "/opt/agentflow/runner/main.ts"
    if os.path.isfile(raw):
        return raw
    repo_runner = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "..", "sandbox", "agentflow-sandbox", "main.ts")
    )
    return repo_runner if os.path.isfile(repo_runner) else _DEFAULT_RUNNER_ENTRY


def build_deno_run_argv(
    *,
    bundle_dir: str,
    network_allowlist: Sequence[str] | None = None,
    runner_entry: str | None = None,
    deno_path: str | None = None,
    daemon: bool = True,
) -> list[str]:
    """Build a ``deno run`` argv for the sandbox runner."""
    resolved_deno = deno_path or resolve_deno_path()
    resolved_runner = runner_entry or resolve_runner_entry()
    argv = [
        resolved_deno,
        "run",
        "--no-prompt",
        "--deny-read",
        f"--allow-read={bundle_dir}",
        "--deny-write",
        "--deny-run",
        "--deny-env",
        *sandbox_import_restriction_flags(),
        "--v8-flags=--max-old-space-size=128",
    ]
    hosts = [host.strip().lower() for host in (network_allowlist or []) if host.strip()]
    if hosts:
        argv.append(f"--allow-net={','.join(hosts)}")
    else:
        argv.append("--deny-net")
    bundle_config = os.path.join(bundle_dir, "deno.json")
    if os.path.isfile(bundle_config):
        argv.extend(["--config", bundle_config])
    argv.append(resolved_runner)
    if daemon:
        argv.append("--daemon")
    argv.extend(["--bundle-dir", bundle_dir])
    return argv


__all__ = [
    "build_deno_run_argv",
    "deno_executable_ready",
    "require_deno_executable",
    "resolve_deno_path",
    "resolve_runner_entry",
]
