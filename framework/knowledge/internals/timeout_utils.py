"""
Hierarchical timeout management for knowledge framework operations.

Provides structured timeout configuration for async operations so they fail
loudly via `asyncio.TimeoutError` instead of hanging.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
import logging
from typing import TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")


class TimeoutCategory(Enum):
    """Categories of operations with different timeout characteristics."""

    EMBEDDING = "embedding"  # AI model inference
    SEARCH = "search"  # Vector database queries
    NETWORK = "network"  # External API calls
    PROCESSING = "processing"  # Document processing


@dataclass
class TimeoutConfig:
    """Timeout configuration with per-category defaults."""

    embedding_timeout: float = 30.0
    search_timeout: float = 20.0
    network_timeout: float = 15.0
    processing_timeout: float = 60.0

    # Multiplier applied when a batch operation crosses the threshold.
    batch_multiplier: float = 1.5

    def get_timeout(
        self,
        category: TimeoutCategory,
        operation: str | None = None,
        batch_size: int | None = None,
    ) -> float:
        """Get the appropriate timeout for a specific operation."""
        timeout: float = getattr(self, f"{category.value}_timeout")

        if batch_size and batch_size > 10:
            timeout *= min(self.batch_multiplier, 1 + (batch_size / 100))

        if operation:
            logger.debug(f"Timeout for {category.value}/{operation}: {timeout:.2f}s")

        return timeout


class TimeoutManager:
    """Executes async work with category-aware timeouts."""

    def __init__(self, config: TimeoutConfig | None = None):
        self.config = config or TimeoutConfig()

    async def execute_with_timeout(
        self,
        func: Callable[..., T],
        category: TimeoutCategory,
        operation: str | None = None,
        batch_size: int | None = None,
        *args,
        **kwargs,
    ) -> T:
        """Execute a function with the timeout that matches its category."""
        timeout = self.config.get_timeout(category, operation, batch_size)
        return await asyncio.wait_for(func(*args, **kwargs), timeout=timeout)


timeout_manager = TimeoutManager()
