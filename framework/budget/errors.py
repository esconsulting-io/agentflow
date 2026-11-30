"""Budget admission failures shared by workload and transport owners."""

from datetime import datetime

from framework.budget.partitions import next_month_reset_utc


class BudgetEnforcementUnavailable(RuntimeError):
    """Raised when budget enforcement cannot run because Redis is not configured.

    Enabled budget enforcement is fail-closed: without the shared Redis
    reservation store, enforced LLM and embedding requests cannot dispatch. Inherits from
    :class:`RuntimeError` so call sites that catch ``RuntimeError`` keep
    working. The FastAPI handler in ``app/asgi.py`` maps this to an actionable
    503 instead of a generic 500.
    """


class BudgetLimitReached(RuntimeError):
    """An applicable provider-extensible budget counter reached its hard cap."""

    def __init__(self, *, period_resets_at: datetime | None = None) -> None:
        self.period_resets_at = period_resets_at or next_month_reset_utc()
        super().__init__("An applicable monthly LLM budget has been reached")


class RunBudgetReached(RuntimeError):
    """The run's own spend cap denied the call before dispatch; no monthly cap was the reason."""

    def __init__(self) -> None:
        super().__init__(
            "Not enough unreserved budget for this provider call. "
            "The run cap includes settled charges and pending reservations. No provider request was sent."
        )


class UserBudgetLimitReached(BudgetLimitReached):
    """The caller's own monthly cap, not the funder's, refused the request before dispatch."""
