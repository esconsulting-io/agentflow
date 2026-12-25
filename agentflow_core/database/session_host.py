"""Session contract for stores that open managed sessions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from agentflow_core.database.tenant_registry import SessionFactory


class SessionHost(Protocol):
    @property
    def async_session_factory(self) -> SessionFactory: ...
