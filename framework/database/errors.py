"""Typed database lifecycle errors shared by framework and API layers."""


class DatabaseBusyError(RuntimeError):
    """Raised when configured database admission capacity is unavailable."""

    def __init__(self, *, scope: str, retry_after_seconds: int):
        self.scope = scope
        self.retry_after_seconds = retry_after_seconds
        super().__init__("Database capacity is temporarily unavailable")


class AgentsNotFoundError(LookupError):
    """Raised when a write names agents that do not exist or are inactive; the write is rolled back."""

    def __init__(self, agent_ids: tuple[str, ...]):
        self.agent_ids = agent_ids
        super().__init__(f"Agents not found: {', '.join(agent_ids)}")


class TenantSchemaNotReady(RuntimeError):
    """The selected tenant is behind the migration required by this application."""
