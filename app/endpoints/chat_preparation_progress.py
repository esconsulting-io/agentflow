"""Step timing and best-effort stream progress for chat preparation."""

import asyncio
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass, field
import time
from typing import Any

from app.endpoints.shared import logger
from framework.observability.metrics import safe_histogram

# Only mapped preparation steps emit user-visible stream progress. Unmapped timed
# steps still record metrics, but intentionally stay silent.
_PREPARATION_PROGRESS_STATUSES = {
    "history": "Loading conversation...",
    "attachments": "Reading attachments...",
    "context_refs": "Resolving context...",
    "kb_search": "Searching knowledge bases...",
    "archival_recall": "Checking memory...",
    "conversation_recall": "Checking related conversations...",
    "user_profile": "Loading profile...",
    "prompt_block_rows": "Loading instructions...",
    "prompt_configs": "Loading prompt configuration...",
    "prompt_blocks": "Building context...",
}


_CHAT_PREPARATION_TIMING_METRIC = "chat_preparation.duration_ms"


def _emit_preparation_timing(name: str, duration_ms: float, *, surface: str) -> None:
    safe_histogram(
        _CHAT_PREPARATION_TIMING_METRIC,
        duration_ms,
        tags=[f"step:{name}", f"surface:{surface}"],
    )


@dataclass
class PreparationProgress:
    gather_label: str
    preparation_progress_callback: Callable[[str, str], Coroutine[Any, Any, None]] | None
    preflight_started_at: float | None
    preflight_timings_ms: Mapping[str, float] | None
    timings: dict[str, float] = field(default_factory=dict)
    emitted_preparation_progress: set[str] = field(default_factory=set)

    def record_preflight(self) -> None:
        if self.preflight_started_at is not None:
            # Endpoint receipt -> preparation start: dedup lock, auth, conversation
            # resolution, replay check, and turn-serialization guard.
            self.record("endpoint_preflight", self.preflight_started_at)
        # Carry endpoint steps through the existing latency-stage pipeline.
        # auth_* dependency timings overlap inside auth_and_agent; these nested
        # diagnostics must not be added together to calculate preflight latency.
        # Steps that did not run for this request are absent, not zero.
        for step_name, duration_ms in (self.preflight_timings_ms or {}).items():
            self.timings[f"preflight.{step_name}"] = duration_ms

    def record(self, name: str, started_at: float) -> None:
        duration_ms = round((time.perf_counter() - started_at) * 1000, 1)
        self.timings[name] = duration_ms
        _emit_preparation_timing(name, duration_ms, surface=self.gather_label)

    def log_preparation_progress_failure(self, name: str, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        logger.error(
            "Failed to publish chat preparation progress",
            event="chat_preparation.progress_publish_failed",
            data={
                "step": name,
                "error_type": type(exc).__name__,
                "error_message": str(exc),
            },
            exc_info=(type(exc), exc, exc.__traceback__),
        )

    async def timed_step(self, name: str, awaitable):
        step_start = time.perf_counter()
        if self.preparation_progress_callback is not None and name not in self.emitted_preparation_progress:
            self.emitted_preparation_progress.add(name)
            status = _PREPARATION_PROGRESS_STATUSES.get(name)
            if status is not None:
                progress_task = asyncio.create_task(
                    self.preparation_progress_callback(name, status),
                    name=f"{self.gather_label}_{name}_progress",
                )
                progress_task.add_done_callback(
                    lambda task, step_name=name: self.log_preparation_progress_failure(step_name, task)
                )
        try:
            return await awaitable
        finally:
            self.record(name, step_start)

    def create_task(self, name: str, awaitable) -> asyncio.Task[Any]:
        return asyncio.create_task(self.timed_step(name, awaitable), name=f"{self.gather_label}_{name}")

    def timeout_label(self, name: str) -> str:
        return name if self.gather_label == "chat" else f"{self.gather_label} {name}"
