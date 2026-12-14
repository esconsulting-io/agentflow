"""Typed registry failures for agent lookup and tenant bootstrap."""

from __future__ import annotations

from sqlalchemy.exc import SQLAlchemyError

# Infrastructure failures every registry-backed read reports as a retryable 503.
DATABASE_UNAVAILABLE_ERRORS = (ConnectionError, RuntimeError, OSError, SQLAlchemyError)


class AgentRegistryError(Exception):
    """Base class for agent registry failures."""


class AgentRegistryUnavailable(AgentRegistryError):
    """Raised when the registry cannot answer because infrastructure is unavailable."""

    def __init__(
        self,
        message: str,
        *,
        tenant_key: str | None = None,
        operation: str | None = None,
        agent_id: str | None = None,
        agent_name: str | None = None,
    ) -> None:
        super().__init__(message)
        self.tenant_key = tenant_key
        self.operation = operation
        self.agent_id = agent_id
        self.agent_name = agent_name

    def to_details(self) -> dict[str, str]:
        details: dict[str, str] = {}
        if self.tenant_key is not None:
            details["tenant"] = self.tenant_key
        if self.operation is not None:
            details["operation"] = self.operation
        if self.agent_id is not None:
            details["agent_id"] = self.agent_id
        if self.agent_name is not None:
            details["agent_name"] = self.agent_name
        return details


class TenantRegistryUnavailable(AgentRegistryUnavailable):
    """Raised when tenant registry initialization cannot complete."""
