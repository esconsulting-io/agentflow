"""Section-owned semantics for generic scoped configuration persistence."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any
from uuid import UUID

if TYPE_CHECKING:
    from framework.plugins.contracts import ScopeRef


class ScopedConfigSectionHandler(ABC):
    """Own one section; prepare durable work in the caller transaction, deliver only after commit."""

    section: str = ""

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


def builtin_scoped_config_sections() -> dict[str, ScopedConfigSectionHandler]:
    # Built-ins remain available to direct service/worker callers before extension startup.
    from framework.budget.scoped_config import (  # noqa: PLC0415  # LAYER-1: cycle via framework.budget.scoped_config
        budget_scoped_config_section,
    )

    return {budget_scoped_config_section.section: budget_scoped_config_section}
