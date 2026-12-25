"""ASYNC-1/ASYNC: blocking calls in async code (ruff ASYNC)."""

from __future__ import annotations

from rules.engine.api import Ruff, Rule

RULE = Rule(
    id="ASYNC-1/ASYNC",
    title="blocking call in async code",
    mode="block",
    detector=Ruff("ASYNC"),
    waiver_cases={
        "owned-deadline": "the function implements its own bounded wait, drain, or per-chunk idle deadline",
        "transport-timeout": "the timeout parameter is required by an async transport protocol or passed to its client",
        "admission-poll": "capacity admission must be re-evaluated with fairness or shared Redis state on each poll",
        "cancellation-cleanup": (
            "local temporary-file cleanup runs synchronously during unwinding so re-cancellation cannot skip it"
        ),
        "path-absolutization": (
            "Path.absolute only reads the process working directory and builds a path; it does not access the file"
        ),
    },
    fix=(
        "Keep the event loop free: `await asyncio.to_thread(...)` for blocking file/SDK work, async clients for "
        "network I/O, `asyncio.sleep` instead of `time.sleep`."
    ),
    example="agentflow_core/knowledge/upload_staging.py:440",
)
