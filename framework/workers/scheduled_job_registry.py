"""Handler registration shared by scheduled job discovery and the worker."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

JobHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any] | None]]


# The handler for each job type. Filled through ``register_job_handler`` at startup; tests scope their own.
# allow[ASYNC-3/module-global-state:import-time-registry]: filled by scheduled_job_handlers registration at startup
job_handlers: dict[str, JobHandler] = {}


def register_job_handler(job_type: str, handler: JobHandler) -> None:
    existing = job_handlers.get(job_type)
    if existing is handler:
        return
    if existing is not None:
        raise ValueError(f"scheduled job handler {job_type!r} is already registered")
    job_handlers[job_type] = handler
