from enum import Enum


class RetryStrategyType(str, Enum):
    """Retry strategies for tools."""

    NONE = "none"
    SIMPLE = "simple"
    EXPONENTIAL_BACKOFF = "exponential_backoff"
    CONDITIONAL = "conditional"
