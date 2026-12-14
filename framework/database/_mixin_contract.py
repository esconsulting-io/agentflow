"""Required database host surface, erased at runtime so mixins inherit no implementation.

Each ``PostgreSQLDatabase`` mixin inherits exactly one ``*Host`` contract. A host combines the
capabilities the mixin calls on ``self`` and the capabilities the mixin itself provides. Listing
the provided capability makes C3 place the abstract declaration after the implementing mixin in
``PostgreSQLDatabase``'s MRO, so the concrete method always wins. Capabilities appear in every
host in one canonical order (the order they are declared below) to keep the MRO consistent.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from abc import ABC, abstractmethod
    from collections.abc import Collection, Mapping, Sequence
    from typing import Any

    from sqlalchemy import Select
    from sqlalchemy.engine import RowMapping
    from sqlalchemy.ext.asyncio import AsyncSession

    from framework.database.base import (
        ConversationPartData,
    )
    from framework.database.migration_models import (
        Agent,
        ConversationPart,
    )
    from framework.database.tenant_registry import SessionFactory
    from framework.models.agent_models import AgentConfig

    class SessionHost(ABC):
        @property
        @abstractmethod
        def async_session_factory(self) -> SessionFactory: ...

    class AgentRows(ABC):
        """Provided by ``PostgreSQLDatabase``."""

        @abstractmethod
        def _agent_to_data(self, db_agent: Agent) -> AgentConfig: ...

        @abstractmethod
        def _apply_updates(
            self,
            db_obj: Any,
            updates: Mapping[str, object],
            *,
            skip_keys: set[str] | None = None,
            skip_none: bool = False,
            allow_none_keys: set[str] | None = None,
        ) -> None: ...

    class AgentAssignment(ABC):
        """Provided by ``_AgentCatalogMixin``."""

        @abstractmethod
        async def assign_skill_to_agents(
            self, agent_ids: list[str], skill_id: str, *, session: AsyncSession
        ) -> None: ...

        @abstractmethod
        async def assign_artifact(
            self, agent_id: str, artifact_id: str, *, session: AsyncSession | None = None
        ) -> bool: ...

    class AgentLock(ABC):
        """Provided by ``_ContentCatalogMixin``."""

        @abstractmethod
        async def lock_active_agents_in_session(self, session: AsyncSession, agent_ids: Sequence[str]) -> None: ...

    class SystemEventParts(ABC):
        """Provided by ``PostgreSQLDatabase``."""

        @abstractmethod
        async def _upsert_system_event_parts(
            self,
            session: AsyncSession,
            *,
            conversation_id: str,
            system_events: Sequence[dict[str, Any]],
        ) -> None: ...

    class ConversationPartsQueries(ABC):
        """Provided by ``_ConversationPartsMixin``."""

        @abstractmethod
        def _conversation_part_to_data(self, db_part: ConversationPart) -> ConversationPartData: ...

        @staticmethod
        @abstractmethod
        def _conversation_parts_query(
            conversation_id: str,
            parent_call_id: str | None = "__unset__",
            limit: int | None = None,
            min_seq: int | None = None,
            part_type: str | None = None,
            part_types: Collection[str] | None = None,
            root_call_id: str | None = None,
            extra_metadata_contains: dict[str, Any] | None = None,
            include_replaced: bool = False,
            newest_first: bool = False,
            root_scope_only: bool = False,
            max_seq: int | None = None,
        ) -> Select[tuple[ConversationPart]]: ...

        @abstractmethod
        async def _get_trace_phase_payload_rows(
            self,
            session: AsyncSession,
            parts: Sequence[ConversationPart | ConversationPartData],
        ) -> Sequence[RowMapping]: ...

        @staticmethod
        @abstractmethod
        def _decode_trace_phase_payload_rows(
            parts: list[ConversationPartData],
            rows: Sequence[RowMapping],
        ) -> list[ConversationPartData]: ...

    class AgentCatalogHost(AgentRows, AgentAssignment, AgentLock, SessionHost): ...

    class ContentCatalogHost(AgentAssignment, AgentLock, SessionHost): ...

    class ConversationPartsHost(SystemEventParts, ConversationPartsQueries, SessionHost): ...

else:
    SessionHost = object
    AgentCatalogHost = object
    ContentCatalogHost = object
    ConversationPartsHost = object
