"""Execute customer tool exports with SugarBun."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import time
from typing import Any, Literal

from agentflow_core.security.redaction import redact_known_secrets
from agentflow_core.tools.sandbox.host_bridge import SandboxHostBridge
from agentflow_core.tools.sandbox.sugarbun_pool import (
    SugarbunToolError,
    SugarbunToolTimeout,
    get_sugarbun_bundle_cache,
    get_sugarbun_worker_pool,
)
from agentflow_core.tools.sandbox.sugarbun_sdk import SugarbunUnavailable, import_sugarbun, sugarbun_source_name

# SugarBun kills the worker at the call deadline; this only bounds a supervisor that stops answering.
_SUPERVISOR_GRACE_SECONDS = 5.0


@dataclass(frozen=True)
class SugarbunExecutionResult:
    success: bool
    result: Any = None
    error: str | None = None
    error_type: Literal["TIMEOUT", "SECURE_EXECUTION_ERROR", "CONFIGURATION_ERROR"] | None = None
    execution_time: float = 0.0


async def execute_sugarbun_export(
    *,
    tenant_id: str,
    source: str,
    source_name: str,
    export_name: str,
    args: dict[str, Any],
    param_names: list[str],
    time_limit: float,
    host_bridge: SandboxHostBridge,
) -> SugarbunExecutionResult:
    """Bundle (cached), then call one export on a warm worker. Every failure is a result, never an exception."""
    start = time.monotonic()

    def failed(error_type: Literal["TIMEOUT", "SECURE_EXECUTION_ERROR", "CONFIGURATION_ERROR"], error: str):
        return SugarbunExecutionResult(
            success=False,
            error=redact_known_secrets(error, host_bridge.resolved_secrets),
            error_type=error_type,
            execution_time=time.monotonic() - start,
        )

    try:
        sugarbun = import_sugarbun()
    except SugarbunUnavailable as exc:
        return failed("CONFIGURATION_ERROR", f"The SugarBun sandbox is unavailable: {exc}")
    try:
        # A first call bundles the module; that work counts against the call's own time limit.
        bundle = await asyncio.wait_for(
            get_sugarbun_bundle_cache().bundle(source, name=source_name), timeout=time_limit
        )
    except TimeoutError:
        return failed("TIMEOUT", f"Tool execution timed out after {time_limit} seconds")
    except (SugarbunUnavailable, OSError) as exc:
        return failed("CONFIGURATION_ERROR", f"The SugarBun sandbox is unavailable: {exc}")
    except sugarbun.SugarbunError as exc:
        return failed("SECURE_EXECUTION_ERROR", f"Toolkit bundle failed: {str(exc).removeprefix('error: ')}")

    bundled_tool = next((tool for tool in bundle.tools if tool["export_name"] == export_name), None)
    if bundled_tool is None:
        return failed("CONFIGURATION_ERROR", f"Toolkit module has no tool export {export_name!r}")
    if bundled_tool["param_names"] != param_names:
        return failed(
            "CONFIGURATION_ERROR",
            f"Tool export {export_name!r} parameters changed since it was registered; validate and import it again",
        )

    async def host_call(name: str, payload: Any) -> Any:
        if not isinstance(payload, dict):
            raise ValueError("Sandbox host call payload must be a JSON object")
        return await host_bridge.handle_async(name, payload)

    remaining = time_limit - (time.monotonic() - start)
    if remaining <= 0:
        return failed("TIMEOUT", f"Tool execution timed out after {time_limit} seconds")
    try:
        result = await asyncio.wait_for(
            get_sugarbun_worker_pool().invoke(
                tenant_id=tenant_id,
                bundle=bundle,
                export_name=export_name,
                args=args,
                time_limit=remaining,
                host_call=host_call,
            ),
            timeout=remaining + _SUPERVISOR_GRACE_SECONDS,
        )
    except (SugarbunToolTimeout, TimeoutError):
        return failed("TIMEOUT", f"Tool execution timed out after {time_limit} seconds")
    except SugarbunToolError as exc:
        return failed("SECURE_EXECUTION_ERROR", str(exc))
    except OSError as exc:
        return failed("CONFIGURATION_ERROR", f"The SugarBun sandbox is unavailable: {exc}")
    # Every call runs in a fresh JavaScript context, so only credentials this call resolved can be echoed.
    result = redact_known_secrets(result, host_bridge.resolved_secrets)
    return SugarbunExecutionResult(success=True, result=result, execution_time=time.monotonic() - start)


def sugarbun_source_name_for_tool(metadata: dict[str, Any]) -> str:
    """Bundle name for a tool's module: the archived filename's suffix (``.../module.js``), else TypeScript."""
    s3_key = metadata.get("module_s3_key")
    if isinstance(s3_key, str) and s3_key:
        return sugarbun_source_name(s3_key.rsplit("/", 1)[-1])
    return "toolkit.ts"


__all__ = ["SugarbunExecutionResult", "execute_sugarbun_export", "sugarbun_source_name_for_tool"]
