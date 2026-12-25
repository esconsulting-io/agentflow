"""Conversation-part lookups keyed by call id: execution parts, cached responses, cancellations, sub-agents."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import Select, and_, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database import conversation_part_queries
from agentflow_core.database.base import (
    AGENT_TEXT_PART_TYPE,
    ConversationPartData,
)
from agentflow_core.database.migration_models import (
    ConversationPart,
    ConversationRun,
    active_parts_filter,
)
from agentflow_core.execution_contract import (
    CACHED_TOOL_RESULT_KEY,
    EXECUTION_RESPONSE_PART_TYPES,
    PENDING_EXECUTION_STATUSES,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.db_session import session_scope

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool

logger = get_logger()


@dataclass(frozen=True, slots=True)
class ConversationCallStore:
    """Conversation-part lookups keyed by call id: execution parts, cached responses, cancellations, sub-agents."""

    db: PostgreSQLSessionPool

    async def get_cancelled_call_roots(
        self, call_ids: list[str], *, session: AsyncSession | None = None
    ) -> dict[str, tuple[str, str]]:
        """Resolve registry handles in one narrow query. A reused handle cannot select a conversation."""
        if not call_ids:
            return {}
        async with session_scope(self.db, session) as scoped:
            result = await scoped.execute(
                select(ConversationPart.call_id, ConversationPart.conversation_id, ConversationPart.root_call_id)
                .where(ConversationPart.call_id.in_(call_ids))
                .distinct()
            )
            matches: dict[str, set[tuple[str, str | None]]] = {}
            for call_id, conversation_id, root in result:
                matches.setdefault(call_id, set()).add((conversation_id, root))
        roots: dict[str, tuple[str, str]] = {}
        for call_id, candidates in matches.items():
            if len(candidates) == 1:
                conversation_id, root = next(iter(candidates))
                if root is not None:
                    roots[call_id] = conversation_id, root
            else:
                logger.warning(
                    "Cancelled handle has ambiguous conversation ancestry",
                    event="cancelled_call_conversation_ambiguous",
                    data={"call_id": call_id},
                )
        return roots

    async def get_parts_by_call_id(
        self, call_id: str, *, session: AsyncSession | None = None
    ) -> list[ConversationPartData]:
        """Get parts produced within a given call_id scope ordered by seq ASC."""
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = (
                    select(ConversationPart)
                    .where(
                        ConversationPart.call_id == call_id,
                    )
                    .order_by(
                        ConversationPart.seq,
                        ConversationPart.started_at,
                        ConversationPart.id,
                    )
                )
                result = await scoped.execute(stmt)
                parts = result.scalars().all()
                return [conversation_part_queries.conversation_part_to_data(p) for p in parts]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get parts by call_id {call_id}")
            raise

    async def get_execution_part_by_call_id(
        self,
        conversation_id: str,
        call_id: str,
        part_types: Collection[str],
        *,
        include_replaced: bool = False,
        session: AsyncSession | None = None,
    ) -> ConversationPartData | None:
        """Get the part of one of ``part_types`` for a call_id scoped to one conversation.

        Only active parts match unless ``include_replaced`` is set, in which case
        an active part still wins over a replaced one. The executor emits one
        request and at most one terminal response per tool_call_id; the
        deterministic order keeps legacy duplicate active rows from returning an
        arbitrary match.
        """
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = (
                    select(ConversationPart)
                    .where(
                        ConversationPart.conversation_id == conversation_id,
                        *(() if include_replaced else (active_parts_filter(),)),
                        ConversationPart.call_id == call_id,
                        ConversationPart.part_type.in_(tuple(part_types)),
                    )
                    .order_by(
                        ConversationPart.replaced_at.is_(None).desc(),
                        ConversationPart.seq,
                        ConversationPart.started_at,
                        ConversationPart.id,
                    )
                    .limit(1)
                )
                result = await scoped.execute(stmt)
                part = result.scalar_one_or_none()
                return conversation_part_queries.conversation_part_to_data(part) if part is not None else None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get execution part by call_id {call_id} in conversation {conversation_id}")
            raise

    async def get_execution_responses_by_cache_id(
        self, conversation_id: str, cache_id: str, *, session: AsyncSession | None = None
    ) -> list[ConversationPartData]:
        """Find an issued alias, retaining replacement evidence and detecting ambiguous active owners.

        Active rows sort first: two rows suffice to distinguish one active owner,
        multiple active owners, a replaced-only alias, and an alias not yet durable.
        """
        async with session_scope(self.db, session) as scoped:
            result = await scoped.execute(
                select(ConversationPart)
                .where(
                    ConversationPart.conversation_id == conversation_id,
                    ConversationPart.part_type.in_(tuple(EXECUTION_RESPONSE_PART_TYPES)),
                    ConversationPart.extra_metadata.op("?")(CACHED_TOOL_RESULT_KEY),
                    ConversationPart.extra_metadata[CACHED_TOOL_RESULT_KEY]["cache_id"].astext == cache_id,
                )
                .order_by(
                    ConversationPart.replaced_at.is_(None).desc(),
                    ConversationPart.seq,
                    ConversationPart.started_at,
                    ConversationPart.id,
                )
                .limit(2)
            )
            return [conversation_part_queries.conversation_part_to_data(part) for part in result.scalars()]

    @staticmethod
    def _finished_sub_agent_invocations_stmt(
        conversation_id: str, tool_name: str, before_seq: int
    ) -> Select[tuple[str | None]]:
        """Select call_ids of finished prior invocations of a named sub-agent.

        Only completed, failed or cancelled invocations contribute prior memory,
        so a still-running same-named sibling's delegated task, injected parent
        messages and in-flight tool calls never leak into a new invocation.
        Replaced invocations are excluded so a regenerate that supersedes a
        sub-agent invocation does not leak its history into the next call.
        """
        return (
            select(ConversationPart.call_id)
            .where(
                ConversationPart.conversation_id == conversation_id,
                active_parts_filter(),
                ConversationPart.part_type == "sub_agent_request",
                ConversationPart.tool_name == tool_name,
                ConversationPart.seq < before_seq,
                ConversationPart.status.notin_(PENDING_EXECUTION_STATUSES),
            )
            .order_by(
                ConversationPart.seq,
                ConversationPart.started_at,
                ConversationPart.id,
            )
        )

    async def get_finished_sub_agent_invocation_call_ids(
        self,
        conversation_id: str,
        tool_name: str,
        before_seq: int,
        *,
        session: AsyncSession | None = None,
    ) -> list[str]:
        """Return the sorted call_ids of finished prior invocations of a named sub-agent."""
        try:
            async with session_scope(self.db, session) as scoped:
                result = await scoped.execute(
                    self._finished_sub_agent_invocations_stmt(conversation_id, tool_name, before_seq)
                )
                return sorted(call_id for call_id in result.scalars() if call_id is not None)
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get finished sub-agent invocations for {tool_name} in {conversation_id}")
            raise

    async def get_sub_agent_history_parts(
        self,
        conversation_id: str,
        tool_name: str,
        before_seq: int,
        *,
        min_seq: int | None = None,
        session: AsyncSession | None = None,
    ) -> list[ConversationPartData]:
        """Get parts from finished previous invocations of a named sub-agent in a conversation.

        Finds the finished prior sub_agent invocations with the given tool_name,
        then loads children before the same seq cutoff (parts whose
        parent_call_id is one of those sub-agent call_ids), ordered by seq.
        Used to construct scoped sub-agent memory.
        """
        try:
            async with session_scope(self.db, session) as scoped:
                sub_agent_stmt = self._finished_sub_agent_invocations_stmt(conversation_id, tool_name, before_seq)
                # Replaced children are filtered for the same reason as the
                # replaced invocations.
                children_stmt = (
                    select(ConversationPart)
                    .where(
                        ConversationPart.conversation_id == conversation_id,
                        active_parts_filter(),
                        ConversationPart.parent_call_id.in_(sub_agent_stmt),
                        ConversationPart.seq < before_seq,
                    )
                    .order_by(
                        ConversationPart.seq,
                        ConversationPart.started_at,
                        ConversationPart.id,
                    )
                )
                if min_seq is not None:
                    children_stmt = children_stmt.where(ConversationPart.seq > min_seq)
                result = await scoped.execute(children_stmt)
                parts = result.scalars().all()
                return [conversation_part_queries.conversation_part_to_data(p) for p in parts]
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get sub-agent history for {tool_name} in {conversation_id}")
            raise

    async def get_completed_follow_up_root_call_id(
        self,
        conversation_id: str,
        seed_part_id: str,
        original_root_call_id: str | None,
        *,
        session: AsyncSession | None = None,
    ) -> str | None:
        """Find one completed final response across the durable attempts of a hidden seed."""
        attempts = select(ConversationRun.root_call_id).where(
            ConversationRun.conversation_id == conversation_id,
            ConversationRun.message_id == seed_part_id,
        )
        roots = ConversationPart.root_call_id.in_(attempts)
        if original_root_call_id is not None:
            roots = or_(roots, ConversationPart.root_call_id == original_root_call_id)
        statement = (
            select(ConversationPart.root_call_id)
            .where(
                ConversationPart.conversation_id == conversation_id,
                ConversationPart.parent_call_id.is_(None),
                ConversationPart.part_type == AGENT_TEXT_PART_TYPE,
                ConversationPart.extra_metadata["final_response"].astext == "true",
                or_(
                    ConversationPart.status == "completed",
                    and_(ConversationPart.status.is_(None), ConversationPart.completed_at.is_not(None)),
                ),
                active_parts_filter(),
                roots,
            )
            .order_by(ConversationPart.seq.desc(), ConversationPart.id.desc())
            .limit(1)
        )
        async with session_scope(self.db, session) as scoped:
            return (await scoped.execute(statement)).scalar_one_or_none()
