"""Shared Cost range and prompt-cache calculations."""

from datetime import datetime, timedelta, timezone
from typing import Literal, TypedDict

from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()
UsageRange = Literal["7d", "30d", "90d", "all"]

RANGE_DAYS: dict[UsageRange, int] = {
    "7d": 7,
    "30d": 30,
    "90d": 90,
}


def usage_since(range_: UsageRange, now: datetime) -> datetime:
    """Lower-bound timestamp for the window. ``all`` returns epoch-UTC.

    Anchored to start-of-day UTC for finite ranges so the SQL window
    covers exactly the N calendar days seeded by ``_empty_by_day``.
    A time-precise ``now - timedelta(days=N)`` would extend a partial
    day further back, causing events on the boundary day to either
    appear as an extra row or to count in totals without a matching
    by_day row.
    """
    if range_ == "all":
        return datetime(1970, 1, 1, tzinfo=timezone.utc)
    today = now.astimezone(timezone.utc).date()
    start_day = today - timedelta(days=RANGE_DAYS[range_] - 1)
    return datetime(start_day.year, start_day.month, start_day.day, tzinfo=timezone.utc)


def safe_ratio(numerator: int | float, denominator: int | float) -> float | None:
    if denominator <= 0:
        return None
    return float(numerator) / float(denominator)


def uncached_input_tokens(input_tokens: int, cached_tokens: int, cache_write_tokens: int) -> int:
    cache_accounted_tokens = cached_tokens + cache_write_tokens
    if cache_accounted_tokens > input_tokens:
        # Keep the dashboard contract non-negative while preserving the raw
        # counters and emitting a data-quality signal for provider/reporting
        # inconsistencies.
        logger.warning(
            "Usage cache token counters exceed input tokens; clamping uncached input tokens to zero",
            event="usage.cache_tokens_exceed_input",
            data={
                "input_tokens": input_tokens,
                "cached_tokens": cached_tokens,
                "cache_write_tokens": cache_write_tokens,
            },
        )
        return 0
    return input_tokens - cache_accounted_tokens


class CacheUsageFields(TypedDict):
    cached_tokens: int
    cache_write_tokens: int
    uncached_input_tokens: int
    cache_hit_rate: float | None


def cache_usage_fields(
    input_tokens: int,
    cached_tokens: int,
    cache_write_tokens: int,
) -> CacheUsageFields:
    return {
        "cached_tokens": cached_tokens,
        "cache_write_tokens": cache_write_tokens,
        "uncached_input_tokens": uncached_input_tokens(input_tokens, cached_tokens, cache_write_tokens),
        "cache_hit_rate": safe_ratio(cached_tokens, input_tokens),
    }
