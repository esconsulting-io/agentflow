"""Sandbox readiness probes and feature flags."""

from __future__ import annotations

from dataclasses import dataclass

from config.settings import settings
from framework.tools.sandbox.deno_executor import DenoSandboxExecutor, deno_runtime_available

DEVELOPMENT_ENVIRONMENTS = frozenset({"dev", "development", "test", "testing", "local"})


@dataclass(frozen=True)
class SandboxProbeResult:
    ready: bool
    mode: str
    execution_time: float = 0.0
    error: str | None = None

    def to_dict(self) -> dict[str, bool | float | str]:
        payload: dict[str, bool | float | str] = {
            "ready": self.ready,
            "mode": self.mode,
            "execution_time": self.execution_time,
        }
        if self.error:
            payload["error"] = self.error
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
    if not deno_runtime_available():
        return SandboxProbeResult(ready=False, mode="deno", error="Deno runtime or sandbox runner entry is unavailable")
    result = DenoSandboxExecutor(timeout=5.0).probe_once()
    if not result.success:
        return SandboxProbeResult(
            ready=False,
            mode="deno",
            execution_time=result.execution_time,
            error=result.error or "sandbox probe failed",
        )
    if result.result != 2:
        return SandboxProbeResult(
            ready=False,
            mode="deno",
            execution_time=result.execution_time,
            error=f"Unexpected probe result: {result.result!r}",
        )
    return SandboxProbeResult(ready=True, mode="deno", execution_time=result.execution_time)


__all__ = [
    "DEVELOPMENT_ENVIRONMENTS",
    "SandboxProbeResult",
    "customer_sandbox_required",
    "customer_toolkits_enabled",
    "probe_sandbox_runner",
]
