"""Bounded process-shutdown orchestration for extension-owned resources."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from agentflow_core.extensions.contributions import ExtensionShutdownHook, extension_contribution_registry
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text

logger = get_logger()


@dataclass(frozen=True, slots=True)
class ExtensionShutdownFailure:
    hook_id: str
    reason: str


async def _run_hook(hook_id: str, hook: ExtensionShutdownHook) -> ExtensionShutdownFailure | None:
    try:
        result = await hook()
        if result is not None:
            raise TypeError("shutdown hooks must return None")
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - extension callbacks can raise arbitrary cleanup errors
        reason = redact_text(str(exc), max_chars=500) or type(exc).__name__
        logger.error(
            f"Extension shutdown hook {hook_id!r} failed: {reason}",
            event="extension.shutdown_hook_failed",
            data={"hook_id": hook_id, "error_type": type(exc).__name__},
            exc_info=True,
        )
        return ExtensionShutdownFailure(hook_id=hook_id, reason=reason)
    return None


async def run_extension_shutdown_hooks(*, timeout_seconds: float) -> tuple[ExtensionShutdownFailure, ...]:
    """Run every configured hook concurrently within one process-wide deadline."""
    if not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be a positive number")

    hooks = extension_contribution_registry.shutdown_hooks()
    if not hooks:
        return ()

    tasks = {
        asyncio.create_task(_run_hook(hook_id, hook), name=f"extension-shutdown:{hook_id}"): hook_id
        for hook_id, hook in hooks
    }
    done, pending = await asyncio.wait(tasks, timeout=float(timeout_seconds))

    failures = [result for task in done if (result := task.result()) is not None]
    if pending:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for task in pending:
            hook_id = tasks[task]
            logger.error(
                f"Extension shutdown hook {hook_id!r} exceeded the shared {timeout_seconds:g}s deadline",
                event="extension.shutdown_hook_timed_out",
                data={"hook_id": hook_id, "timeout_seconds": float(timeout_seconds)},
            )
            failures.append(ExtensionShutdownFailure(hook_id=hook_id, reason="timed out"))

    return tuple(sorted(failures, key=lambda failure: failure.hook_id))


__all__ = ["ExtensionShutdownFailure", "run_extension_shutdown_hooks"]
