"""Small read projections for Agent Lab availability and lane status."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select, tuple_
from sqlalchemy.orm import aliased

from framework.database.base import ConversationRunStatus
from framework.database.connection import get_database
from framework.database.migration_models import Agent, AgentSubagents, ConversationRun
from framework.models.agent_models import AgentConfig
from framework.services.agent_tool_assignment_service import get_active_agent_tool_counts
from framework.services.tenant_config_service import get_agent_display_name_overrides


async def list_available_agent_lab_agent_ids(internal_system_names: set[str]) -> set[str]:
    """Apply catalog visibility without constructing agents or reading their tools."""
    parent = aliased(Agent)
    active_parent = (
        select(AgentSubagents.child_id)
        .join(parent, parent.id == AgentSubagents.parent_id)
        .where(AgentSubagents.child_id == Agent.id, AgentSubagents.is_active.is_(True), parent.is_active.is_(True))
        .exists()
    )
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = (
            await session.execute(
                select(
                    Agent.id,
                    Agent.name,
                    Agent.is_system_agent,
                    Agent.extra_metadata["ui_created"].label("ui_created"),
                    active_parent.label("has_parent"),
                ).where(Agent.is_active.is_(True))
            )
        ).all()
    return {
        row.id
        for row in rows
        if row.has_parent
        or (row.ui_created is not True and not (row.is_system_agent and row.name in internal_system_names))
    }


@dataclass(frozen=True)
class AgentLabRunState:
    status: ConversationRunStatus
    error_info: dict[str, Any] | None


async def get_agent_lab_run_states(
    message_ids_by_conversation: Mapping[str, Sequence[str]],
) -> dict[tuple[str, str], AgentLabRunState]:
    """Read the latest state for each exact lane/message pair in one query.

    A retry for one message must not consume another message's result slot.
    """
    pairs = [
        (conversation_id, message_id)
        for conversation_id, message_ids in message_ids_by_conversation.items()
        for message_id in dict.fromkeys(message_ids)
    ]
    if not pairs:
        return {}
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = (
            await session.execute(
                select(
                    ConversationRun.conversation_id,
                    ConversationRun.message_id,
                    ConversationRun.status,
                    ConversationRun.error_info,
                )
                .where(tuple_(ConversationRun.conversation_id, ConversationRun.message_id).in_(pairs))
                .distinct(ConversationRun.conversation_id, ConversationRun.message_id)
                .order_by(
                    ConversationRun.conversation_id,
                    ConversationRun.message_id,
                    ConversationRun.updated_at.desc(),
                    ConversationRun.id.desc(),
                )
            )
        ).all()
    return {(row.conversation_id, row.message_id): AgentLabRunState(row.status, row.error_info) for row in rows}


@dataclass(frozen=True)
class AgentLabCandidateData:
    agents: list[AgentConfig]
    parent_ids: dict[str, str]
    tool_counts: dict[str, int]
    display_names: dict[str, str]


async def load_agent_lab_candidate_data() -> AgentLabCandidateData:
    """Read catalog fields and enrichment on one lease; construct models after release."""
    parent = aliased(Agent)
    anchor_parent = (
        select(func.min(AgentSubagents.parent_id))
        .join(parent, parent.id == AgentSubagents.parent_id)
        .where(AgentSubagents.child_id == Agent.id, AgentSubagents.is_active.is_(True), parent.is_active.is_(True))
        .correlate(Agent)
        .scalar_subquery()
    )
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = (
            await session.execute(
                select(
                    Agent.id,
                    Agent.name,
                    Agent.description,
                    Agent.icon,
                    Agent.icon_type,
                    Agent.is_system_agent,
                    Agent.llm_config,
                    Agent.memory_policy,
                    Agent.enable_reflection,
                    Agent.extra_metadata["label"].label("label"),
                    Agent.extra_metadata["icon_color"].label("icon_color"),
                    Agent.extra_metadata["ui_created"].label("ui_created"),
                    anchor_parent.label("parent_id"),
                )
                .where(Agent.is_active.is_(True))
                .order_by(Agent.updated_at.desc())
            )
        ).all()
        tool_counts = await get_active_agent_tool_counts(db, [row.id for row in rows], session=session)
        display_names = await get_agent_display_name_overrides(session=session)
    agents = [
        AgentConfig(
            id=row.id,
            name=row.name,
            description=row.description,
            icon=row.icon,
            icon_type=row.icon_type,
            is_system_agent=row.is_system_agent,
            llm_config=row.llm_config,
            memory_policy=row.memory_policy,
            enable_reflection=row.enable_reflection,
            label=row.label,
            icon_color=row.icon_color,
            metadata={"ui_created": row.ui_created},
        )
        for row in rows
    ]
    return AgentLabCandidateData(
        agents, {row.id: row.parent_id for row in rows if row.parent_id is not None}, tool_counts, display_names
    )
