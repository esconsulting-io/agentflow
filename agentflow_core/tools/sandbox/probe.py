"""Sandbox readiness probes and feature flags."""

from __future__ import annotations

from dataclasses import dataclass
import time

from agentflow_core.config.settings import settings
from agentflow_core.tools.sandbox.sugarbun_sdk import SugarbunUnavailable, import_sugarbun

DEVELOPMENT_ENVIRONMENTS = frozenset({"dev", "development", "test", "testing", "local"})
_SUGARBUN_PROBE_SOURCE = "export function add_a_number(a, b) {\n  return a + b;\n}\n"


@dataclass(frozen=True)
class SandboxProbeResult:
    ready: bool
    mode: str
    execution_time: float = 0.0
    error: str | None = None
    memory_limit: str | None = None

    def to_dict(self) -> dict[str, bool | float | str]:
        payload: dict[str, bool | float | str] = {
            "ready": self.ready,
            "mode": self.mode,
            "execution_time": self.execution_time,
        }
        if self.error:
            payload["error"] = self.error
        if self.memory_limit:
            payload["memory_limit"] = self.memory_limit
        return payload


def customer_toolkits_enabled() -> bool:
    return settings.CUSTOMER_TOOLKITS_ENABLED


def customer_sandbox_required() -> bool:
    if not customer_toolkits_enabled():
        return False
    required = settings.CUSTOMER_TOOLKITS_REQUIRE_SANDBOX_RUNNER
    if required is not None:
        return required
    environment = settings.ENVIRONMENT.strip().lower()
    return bool(environment and environment not in DEVELOPMENT_ENVIRONMENTS)


def probe_sandbox_runner() -> SandboxProbeResult:
    """Spawn one warm SugarBun worker, bind it to a one-tool bundle, and call it with no grants."""
    start = time.monotonic()
    try:
        sugarbun = import_sugarbun()
    except SugarbunUnavailable as exc:
        return SandboxProbeResult(ready=False, mode="sugarbun", error=str(exc))
    try:
        with sugarbun.Worker.spawn(memory_mb=128) as worker:
            worker.load_source(_SUGARBUN_PROBE_SOURCE, name="toolkit.js")
            value = worker.call("add_a_number", {"a": 1, "b": 1}, allow_net=[], timeout_s=5).value
            memory_limit = worker.memory_limit
    except (sugarbun.SugarbunError, sugarbun.CliNotFoundError, OSError) as exc:
        return SandboxProbeResult(ready=False, mode="sugarbun", execution_time=time.monotonic() - start, error=str(exc))
    if value != 2:
        return SandboxProbeResult(
            ready=False,
            mode="sugarbun",
            execution_time=time.monotonic() - start,
            error=f"Unexpected probe result: {value!r}",
        )
    return SandboxProbeResult(
        ready=True, mode="sugarbun", execution_time=time.monotonic() - start, memory_limit=memory_limit
    )


__all__ = [
    "DEVELOPMENT_ENVIRONMENTS",
    "SandboxProbeResult",
    "customer_sandbox_required",
    "customer_toolkits_enabled",
    "probe_sandbox_runner",
]
