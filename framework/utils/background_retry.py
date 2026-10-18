"""Shared durable no-progress bounds; deadlines do not schedule worker wake-ups."""

MAX_NO_PROGRESS_STREAK = 8
NO_PROGRESS_BACKOFF_BASE_SECONDS = 300
NO_PROGRESS_BACKOFF_CAP_SECONDS = 21600
# Callers update a progress row aliased p, in the same transaction as claim release.
BACKOFF_SECONDS_SQL = "LEAST(:backoff_base * power(2, LEAST(p.failure_streak, 16)), :backoff_cap)"


def retry_parameters() -> dict[str, int]:
    return {
        "max_streak": MAX_NO_PROGRESS_STREAK,
        "backoff_base": NO_PROGRESS_BACKOFF_BASE_SECONDS,
        "backoff_cap": NO_PROGRESS_BACKOFF_CAP_SECONDS,
    }
