"""
Timeout management for knowledge framework operations.

Provides structured timeout configuration for async operations so they fail
loudly via `asyncio.TimeoutError` instead of hanging.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

T = TypeVar("T")


@dataclass
class TimeoutConfig:
    """Timeout configuration for search operations.

    ``search_timeout`` of ``None`` resolves from the search-defaults YAML
    (``retrieval_tool_timeout``), which sits above the ladder's per-KB budget
    so slow stages fail at their own layer with a specific error instead of
    tripping this generic outer timeout first.
    """

    search_timeout: float | None = None

    # Multiplier applied when a batch operation crosses the threshold.
    batch_multiplier: float = 1.5

    def get_timeout(self, batch_size: int | None = None) -> float:
        """Return the search timeout, scaled for large batches."""
        if self.search_timeout is not None:
            timeout: float = self.search_timeout
        else:
            from framework.knowledge.search_config import get_performance_constant

            timeout = float(get_performance_constant("retrieval_tool_timeout", 32.0))

        if batch_size and batch_size > 10:
            timeout *= min(self.batch_multiplier, 1 + (batch_size / 100))

        return timeout


class TimeoutManager:
    """Executes async search work with a configurable timeout."""

    def __init__(self, config: TimeoutConfig | None = None):
        self.config = config or TimeoutConfig()

    async def execute_with_timeout(
        self,
        func: Callable[..., T],
        batch_size: int | None = None,
        *args,
        **kwargs,
    ) -> T:
        """Execute a function with the search timeout."""
        timeout = self.config.get_timeout(batch_size)
        return await asyncio.wait_for(func(*args, **kwargs), timeout=timeout)


timeout_manager = TimeoutManager()
