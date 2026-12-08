"""ASYNC-1/ASYNC: blocking calls in async code (ruff ASYNC)."""

from __future__ import annotations

from rules.engine.api import Ruff, Rule

RULE = Rule(
    id="ASYNC-1/ASYNC",
    title="blocking call in async code",
    mode="ratchet",
    detector=Ruff("ASYNC"),
    fix=(
        "Keep the event loop free: `await asyncio.to_thread(...)` for blocking file/SDK work, async clients for "
        "network I/O, `asyncio.sleep` instead of `time.sleep`."
    ),
    example="framework/knowledge/upload_staging.py:440",
)
