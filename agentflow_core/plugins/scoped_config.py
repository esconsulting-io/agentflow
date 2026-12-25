"""Section-owned semantics for generic scoped configuration persistence."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any
from uuid import UUID

if TYPE_CHECKING:
    from agentflow_core.plugins.contracts import ScopeRef


class ScopedConfigSectionHandler(ABC):
    """Own one section; prepare durable work in the caller transaction, deliver only after commit."""

    section: str = ""
    allow_implicit_removal: bool = True

    @abstractmethod
    def validate(self, *, scope: ScopeRef, value: Any) -> None: ...

    @abstractmethod
    async def prepare(
        self,
        session: Any,
        *,
        scope: ScopeRef,
        user_id: str | None,
        old: Any,
        new: Any,
        request_id: str | None,
        reason: str,
    ) -> tuple[UUID, ...]: ...

    @abstractmethod
    async def deliver(self, db: Any, changes: tuple[UUID, ...]) -> None: ...
