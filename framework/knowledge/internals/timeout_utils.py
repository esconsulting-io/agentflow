"""The one timeout budget of a knowledge-base search, which fails loudly with ``TimeoutError`` instead of hanging."""

from dataclasses import dataclass


@dataclass
class TimeoutConfig:
    """Timeout configuration for search operations.

    ``search_timeout`` of ``None`` resolves from the search-defaults YAML
    (``retrieval_tool_timeout``). The retrieval tool and the search endpoints
    each bound a whole search with it; the search itself has no inner budgets.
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
