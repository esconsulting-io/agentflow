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
    from datetime import date, datetime
    from typing import Any

    from sqlalchemy import Select
    from sqlalchemy.engine import RowMapping
    from sqlalchemy.ext.asyncio import AsyncSession

    from framework.database.base import (
        ArtifactData,
        ConversationData,
        ConversationMarkerData,
        ConversationPartData,
        ConversationRunData,
    )
    from framework.database.conversation_pages import ConversationPagePosition
    from framework.database.migration_models import (
        Agent,
        ArtifactInstance,
        Attachment,
        Conversation,
        ConversationMarker,
        ConversationPart,
        ConversationRun,
        ExecutionMetric,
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

    class CatalogRowDeletes(ABC):
        """Provided by ``_ContentCatalogMixin``."""

        @abstractmethod
        async def _delete_by_id(
            self, model: type, row_id: str, label: str, *, session: AsyncSession | None = None
        ) -> bool: ...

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

    class ConversationRows(ABC):
        """Provided by ``PostgreSQLDatabase``."""

        @abstractmethod
        def _conversation_list_filters(
            self,
            *,
            user_id: str | None = None,
            owner_user_id: str | None = None,
            owner_user_ids: Sequence[str] | None = None,
            agent_id: str | None = None,
            feedback: str | None = None,
            topic_id: str | None = None,
            created_from: date | None = None,
            created_before: date | None = None,
            origin_type: str | None = None,
            metadata_key: str | None = None,
            metadata_contains: dict[str, Any] | None = None,
            context_ref_filter: dict[str, str] | None = None,
            exclude_origin_type: str | None = None,
            attention_status: str | None = None,
            attention_user_id: str | None = None,
            access_level: str | None = None,
            unread: bool | None = None,
            viewer_user_id: str | None = None,
            scope_partition_key: str | None = None,
            conversation_id: str | None = None,
            scope_partition_keys: tuple[str, ...] | None = None,
        ) -> list[Any]: ...

        @abstractmethod
        def _conversation_to_data(
            self,
            db_conversation: Conversation,
            *,
            has_active_generation: bool = False,
            message_count: int | None = None,
            attention_status: str | None = None,
            active_goal_attention_since: datetime | None = None,
            last_read_at: datetime | None = None,
            access_level: str | None = None,
            has_positive_feedback: bool = False,
            has_negative_feedback: bool = False,
            latest_run_status: str | None = None,
        ) -> ConversationData: ...

        @abstractmethod
        def _conversation_run_to_data(self, db_run: ConversationRun) -> ConversationRunData: ...

        @abstractmethod
        def _conversation_marker_to_data(self, db_marker: ConversationMarker) -> ConversationMarkerData: ...

        @staticmethod
        @abstractmethod
        def _conversation_runs_query(
            conversation_id: str,
            *,
            status: str | None = None,
            statuses: Sequence[str] | None = None,
            include_runs_with_active_children: bool = False,
            message_id: str | None = None,
            message_ids: Sequence[str] | None = None,
            origin_type: str | None = None,
            limit: int | None = 50,
            after: ConversationPagePosition | None = None,
        ) -> Select[tuple[ConversationRun]]: ...

        @abstractmethod
        def _conversation_markers_query(
            self,
            conversation_id: str,
            *,
            user_id: str | None = None,
            kind: str | None = None,
            state: str | None = None,
            limit: int | None = 100,
            after: ConversationPagePosition | None = None,
        ) -> Select[tuple[ConversationMarker]]: ...

        @staticmethod
        @abstractmethod
        def _conversation_metrics_query(conversation_id: str) -> Select[tuple[ExecutionMetric]]: ...

    class AttachmentQueries(ABC):
        """Provided by ``_AttachmentsMixin``."""

        @staticmethod
        @abstractmethod
        def _conversation_attachments_query(conversation_id: str) -> Select[tuple[Attachment]]: ...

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

    class ConversationPageSummaries(ABC):
        """Provided by ``_ConversationPagesMixin``."""

        @abstractmethod
        async def _conversation_page_summaries(
            self, session: AsyncSession, conversation_ids: list[str]
        ) -> dict[str, tuple[str | None, bool, bool, bool]]: ...

    class ConversationAccess(ABC):
        """Provided by ``_GrantsMixin``."""

        @staticmethod
        @abstractmethod
        def _conversation_grant_exists(*, user_id: str, required_access_level: str) -> Any: ...

        @abstractmethod
        async def _conversation_access_levels(
            self,
            session: AsyncSession,
            conversation_ids: list[str],
            *,
            user_id: str | None,
        ) -> dict[str, str]: ...

    class ArtifactRows(ABC):
        """Provided by ``PostgreSQLDatabase``."""

        @abstractmethod
        def _artifact_to_data(self, db_artifact: ArtifactInstance) -> ArtifactData: ...

    class AgentCatalogHost(AgentRows, AgentAssignment, AgentLock, SessionHost): ...

    class AttachmentsHost(CatalogRowDeletes, AttachmentQueries, ConversationAccess, SessionHost): ...

    class ConversationArtifactsHost(ArtifactRows, SessionHost): ...

    class ContentCatalogHost(AgentAssignment, AgentLock, CatalogRowDeletes, SessionHost): ...

    class ConversationCallLookupsHost(ConversationPartsQueries, SessionHost): ...

    class ConversationPartsHost(SystemEventParts, ConversationPartsQueries, SessionHost): ...

    class ConversationPagesHost(ConversationPageSummaries): ...

    class ConversationSearchHost(ConversationRows, ConversationPageSummaries, ConversationAccess, SessionHost): ...

    class ConversationTimelineHost(
        ConversationRows, AttachmentQueries, ConversationPartsQueries, ConversationAccess, SessionHost
    ): ...

    class GrantsHost(ConversationAccess, SessionHost): ...
else:
    SessionHost = object
    AgentCatalogHost = object
    AttachmentsHost = object
    ContentCatalogHost = object
    ConversationArtifactsHost = object
    ConversationCallLookupsHost = object
    ConversationPartsHost = object
    ConversationPagesHost = object
    ConversationSearchHost = object
    ConversationTimelineHost = object
    GrantsHost = object
