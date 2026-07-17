"""Typed database lifecycle errors shared by framework and API layers."""


class DatabaseBusyError(RuntimeError):
    """Raised when configured database admission capacity is unavailable."""

    def __init__(self, *, scope: str, retry_after_seconds: int):
        self.scope = scope
        self.retry_after_seconds = retry_after_seconds
        super().__init__("Database capacity is temporarily unavailable")
