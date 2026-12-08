"""Execute customer tools in a Deno sandbox."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
import tempfile
import time
from typing import Any

from framework.tools.sandbox.bundle import materialize_sandbox_bundle
from framework.tools.sandbox.channel import SandboxWorkerTimeoutError
from framework.tools.sandbox.deno_argv import build_deno_run_argv, deno_executable_ready, resolve_runner_entry
from framework.tools.sandbox.host_bridge import SandboxHostBridge
from framework.tools.sandbox.worker_pool import SandboxWorker, get_sandbox_worker_pool


@dataclass
class DenoSandboxExecutionResult:
    success: bool
    result: Any = None
    output: str = ""
    error: str | None = None
    execution_time: float = 0.0


@dataclass(frozen=True)
class DenoSandboxExecutor:
    """Invoke exported tool functions through the warm Deno worker pool."""

    timeout: float = 10.0

    def execute_export(
        self,
        *,
        tenant_id: str,
        timeout: float | None = None,
        source: str,
        export_name: str,
        args: dict[str, Any],
        param_names: list[str] | tuple[str, ...] | None = None,
        network_allowlist: list[str] | tuple[str, ...] | None = None,
        host_bridge: SandboxHostBridge | None = None,
    ) -> DenoSandboxExecutionResult:
        """Invoke ``export_name``; raises ``SandboxWorkerTimeoutError`` when the call exceeds ``timeout``."""
        start = time.monotonic()
        source_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
        try:
            result = get_sandbox_worker_pool().invoke(
                tenant_id=tenant_id,
                source=source,
                source_hash=source_hash,
                export_name=export_name,
                args=args,
                param_names=list(param_names or ()),
                network_allowlist=network_allowlist or (),
                timeout=self.timeout if timeout is None else timeout,
                host_bridge=host_bridge,
            )
        except SandboxWorkerTimeoutError:
            raise
        except Exception as exc:  # noqa: BLE001 - convert worker failures to the declared sandbox result contract
            return DenoSandboxExecutionResult(
                success=False,
                error=str(exc),
                execution_time=time.monotonic() - start,
            )
        return DenoSandboxExecutionResult(
            success=True,
            result=result,
            output=json.dumps(result, default=str) if result is not None else "",
            execution_time=time.monotonic() - start,
        )

    def probe_once(self) -> DenoSandboxExecutionResult:
        """Run one deny-net probe call on a fresh worker outside the pool."""
        source = """
/** @tool @description probe */
export function add_a_number(a, b) {
  return a + b;
}
"""
        start = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="agentflow-sandbox-probe-") as bundle_dir:
            materialize_sandbox_bundle(bundle_dir=bundle_dir, source=source)
            try:
                worker = SandboxWorker(
                    argv=build_deno_run_argv(bundle_dir=bundle_dir, network_allowlist=()),
                    network_allowlist=(),
                    announces_ready=False,
                )
            except OSError as exc:
                return DenoSandboxExecutionResult(
                    success=False, error=str(exc), execution_time=time.monotonic() - start
                )
            try:
                result = worker.invoke(
                    export_name="add_a_number",
                    args={"a": 1, "b": 1},
                    param_names=["a", "b"],
                    timeout=max(self.timeout, 5.0),
                )
            except Exception as exc:  # noqa: BLE001 - convert worker failures to the declared sandbox probe result
                return DenoSandboxExecutionResult(
                    success=False,
                    error=f"{exc}; output: {worker.diagnostics()}",
                    execution_time=time.monotonic() - start,
                )
            finally:
                worker.close()
        return DenoSandboxExecutionResult(success=True, result=result, execution_time=time.monotonic() - start)


def deno_runtime_available() -> bool:
    return deno_executable_ready() and os.path.isfile(resolve_runner_entry())


__all__ = ["DenoSandboxExecutionResult", "DenoSandboxExecutor", "deno_runtime_available"]
