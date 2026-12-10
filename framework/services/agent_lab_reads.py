"""Small read projections for Agent Lab availability and lane status."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import aliased

from framework.database.base import ConversationRunStatus
from framework.database.connection import get_database
from framework.database.migration_models import Agent, AgentSubagents, ConversationPart
from framework.models.agent_models import AgentConfig
from framework.security.redaction import redact_text, redact_value
from framework.services.agent_lab_conversations import agent_lab_lane_job_id
from framework.services.agent_tool_assignment_service import get_active_agent_tool_counts
from framework.services.tenant_config_service import get_agent_display_name_overrides
from framework.utils.db_session import session_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def has_agent_adoption_origin(metadata: Mapping[str, Any]) -> bool:
    return any(
        isinstance(origin := metadata.get(key), dict)
        and isinstance(origin.get(identifier), str)
        and bool(origin[identifier])
        for key, identifier in (("agent_lab_origin", "session_id"), ("evaluation_origin", "run_id"))
    )


async def list_available_agent_lab_agent_ids(
    internal_system_names: set[str], *, session: "AsyncSession | None" = None
) -> set[str]:
    """Apply catalog visibility without constructing agents or reading their tools."""
    parent = aliased(Agent)
    active_parent = (
        select(AgentSubagents.child_id)
        .join(parent, parent.id == AgentSubagents.parent_id)
        .where(AgentSubagents.child_id == Agent.id, AgentSubagents.live(), parent.is_active.is_(True))
        .exists()
    )
    db = await get_database()
    async with session_scope(db, session) as read_session:
        rows = (
            await read_session.execute(
                select(
                    Agent.id,
                    Agent.name,
                    Agent.is_system_agent,
                    Agent.extra_metadata["ui_created"].label("ui_created"),
                    Agent.extra_metadata["agent_lab_origin"].label("agent_lab_origin"),
                    Agent.extra_metadata["evaluation_origin"].label("evaluation_origin"),
                    active_parent.label("has_parent"),
                ).where(Agent.is_active.is_(True))
            )
        ).all()
    return {
        row.id
        for row in rows
        if row.has_parent
        or (
            not (row.is_system_agent and row.name in internal_system_names)
            and (
                row.ui_created is not True
                or has_agent_adoption_origin(
                    {"agent_lab_origin": row.agent_lab_origin, "evaluation_origin": row.evaluation_origin}
                )
            )
        )
    }


@dataclass(frozen=True)
class AgentLabRunState:
    status: ConversationRunStatus
    error_info: dict[str, Any] | None


async def get_agent_lab_run_states(
    message_ids_by_conversation: Mapping[str, Sequence[str]],
    *,
    session: "AsyncSession | None" = None,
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
    async with session_scope(db, session) as read_session:
        rows = (
            await read_session.execute(
                text("""
                    SELECT p.conversation_id, p.message_id, r.status AS run_status, r.error_info,
                           j.status AS job_status, j.error AS job_error
                    FROM unnest(CAST(:conversations AS text[]), CAST(:messages AS text[]), CAST(:jobs AS text[]))
                        AS p(conversation_id, message_id, job_id)
                    LEFT JOIN LATERAL (
                        SELECT status, error_info FROM conversation_runs
                        WHERE conversation_id=p.conversation_id AND message_id=p.message_id
                        ORDER BY updated_at DESC, id DESC LIMIT 1
                    ) r ON true
                    LEFT JOIN batch_jobs j ON r.status IS NULL AND j.id=p.job_id
                    WHERE r.status IS NOT NULL OR j.status IS NOT NULL
                """),
                {
                    "conversations": [conversation_id for conversation_id, _ in pairs],
                    "messages": [message_id for _, message_id in pairs],
                    "jobs": [agent_lab_lane_job_id(*pair) for pair in pairs],
                },
            )
        ).all()
    job_statuses: dict[str, ConversationRunStatus] = {
        "queued": "queued",
        "processing": "running",
        "completed": "completed",
        "failed": "failed",
        "cancelled": "cancelled",
    }
    states = {}
    for row in rows:
        if row.run_status is not None:
            state = AgentLabRunState(row.run_status, row.error_info)
        else:
            status = job_statuses[row.job_status]
            error = None
            if status == "failed":
                reauthorization = isinstance(row.job_error, str) and row.job_error.startswith(
                    "agent_lab_reauthorization_required:"
                )
                error = {
                    "error_type": "LabReauthorizationRequired" if reauthorization else "LabDispatchFailed",
                    "error_message": (
                        "This saved run needs your current sign-in. Authorize and retry to continue."
                        if reauthorization
                        else "The saved run could not be started. Retry the response."
                    ),
                    "retryable": True,
                }
            state = AgentLabRunState(status, error)
        states[row.conversation_id, row.message_id] = state
    return states


@dataclass(frozen=True)
class AgentLabCandidateData:
    agents: list[AgentConfig]
    parent_ids: dict[str, str]
    tool_counts: dict[str, int]
    display_names: dict[str, str]


async def load_agent_lab_candidate_data(*, session: "AsyncSession | None" = None) -> AgentLabCandidateData:
    """Read catalog fields and enrichment on one lease; construct models after release."""
    parent = aliased(Agent)
    anchor_parent = (
        select(func.min(AgentSubagents.parent_id))
        .join(parent, parent.id == AgentSubagents.parent_id)
        .where(AgentSubagents.child_id == Agent.id, AgentSubagents.live(), parent.is_active.is_(True))
        .correlate(Agent)
        .scalar_subquery()
    )
    db = await get_database()
    async with session_scope(db, session) as read_session:
        rows = (
            await read_session.execute(
                select(
                    Agent.id,
                    Agent.name,
                    Agent.description,
                    Agent.icon,
                    Agent.is_system_agent,
                    Agent.llm_config,
                    Agent.memory_policy,
                    Agent.extra_metadata["label"].label("label"),
                    Agent.extra_metadata["icon_color"].label("icon_color"),
                    Agent.extra_metadata["ui_created"].label("ui_created"),
                    Agent.extra_metadata["agent_lab_origin"].label("agent_lab_origin"),
                    Agent.extra_metadata["evaluation_origin"].label("evaluation_origin"),
                    anchor_parent.label("parent_id"),
                )
                .where(Agent.is_active.is_(True))
                .order_by(Agent.updated_at.desc())
            )
        ).all()
        tool_counts = await get_active_agent_tool_counts(db, [row.id for row in rows], session=read_session)
        display_names = await get_agent_display_name_overrides(session=read_session)
    agents = [
        AgentConfig(
            id=row.id,
            name=row.name,
            description=row.description,
            icon=row.icon,
            is_system_agent=row.is_system_agent,
            llm_config=row.llm_config,
            memory_policy=row.memory_policy,
            label=row.label,
            icon_color=row.icon_color,
            metadata={
                "ui_created": row.ui_created,
                "agent_lab_origin": row.agent_lab_origin,
                "evaluation_origin": row.evaluation_origin,
            },
        )
        for row in rows
    ]
    return AgentLabCandidateData(
        agents, {row.id: row.parent_id for row in rows if row.parent_id is not None}, tool_counts, display_names
    )


async def source_turn_tool_errors(
    conversation_id: str, user_part_id: str, assistant_part_id: str, *, session: "AsyncSession | None" = None
) -> list[str]:
    """Project only errors between the selected question and answer, scoped to its run when recorded."""
    user = aliased(ConversationPart)
    answer = aliased(ConversationPart)
    part = ConversationPart
    output_error = part.output_data["error"]
    stmt = (
        select(part.tool_name, part.error_info, output_error)
        .select_from(part)
        .join(user, user.conversation_id == part.conversation_id)
        .join(answer, answer.conversation_id == part.conversation_id)
        .where(
            part.conversation_id == conversation_id,
            user.id == user_part_id,
            answer.id == assistant_part_id,
            part.seq > user.seq,
            part.seq <= answer.seq,
            part.part_type == "tool_response",
            part.replaced_at.is_(None),
            or_(answer.root_call_id.is_(None), part.root_call_id == answer.root_call_id),
            or_(part.error_info.is_not(None), part.output_data.has_key("error")),
        )
        .order_by(part.seq)
    )
    db = await get_database()
    async with session_scope(db, session) as read_session:
        rows = (await read_session.execute(stmt)).all()
    return [
        redact_text(f"{tool}: {redact_value(error)}", max_chars=500)
        for tool, info, output in rows
        if (error := info or output)
    ]
