"""Sandbox readiness probes and feature flags."""

from __future__ import annotations

from dataclasses import dataclass
import os

from framework.tools.sandbox.deno_executor import DenoSandboxExecutor, deno_runtime_available

_TRUTHY_ENV_VALUES = {"1", "true", "yes", "on"}
DEVELOPMENT_ENVIRONMENTS = frozenset({"dev", "development", "test", "testing", "local"})


def env_flag_enabled(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in _TRUTHY_ENV_VALUES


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
    raw = os.getenv("CUSTOMER_TOOLKITS_ENABLED")
    if raw is None:
        return True
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def customer_sandbox_required() -> bool:
    if not customer_toolkits_enabled():
        return False
    raw = os.getenv("CUSTOMER_TOOLKITS_REQUIRE_SANDBOX_RUNNER")
    if raw is not None:
        return raw.strip().lower() in _TRUTHY_ENV_VALUES
    environment = os.getenv("ENVIRONMENT", "").strip().lower()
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
    "env_flag_enabled",
    "customer_sandbox_required",
    "customer_toolkits_enabled",
    "probe_sandbox_runner",
]
