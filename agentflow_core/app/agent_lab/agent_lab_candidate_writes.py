"""Atomic Lab candidate configuration and linked conversation writes."""

from collections.abc import Sequence
from typing import Any, cast
import uuid

from pydantic import JsonValue
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agent_lab.conversations import agent_lab_candidate_experiment_id, agent_lab_lane_job_id
from agentflow_core.context.turn_input import TURN_INPUT_ENRICHMENT_KEY, extract_turn_input_content
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.database import row_mapping
from agentflow_core.database.base import (
    AGENT_LAB_ORIGIN_TYPE,
    AGENT_TEXT_PART_TYPE,
    SYSTEM_EVENT_PART_TYPE,
    ConversationData,
    ConversationPartData,
)
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_stream_notifications import notify_conversation_stream_changed
from agentflow_core.database.migration_models import BatchJob, Conversation, ConversationPart, ConversationRun
from agentflow_core.database.outbox_contract import HANDLER_CLEANUP_DELETED_CONVERSATIONS
from agentflow_core.evals.lab_seed_history import SEED_HISTORY_METADATA_KEY, SEED_HISTORY_TURNS, SeedHistoryTurn
from agentflow_core.outbox_service import enqueue_outbox_in_session, schedule_outbox_apply
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import write_scope
from agentflow_core.utils.json_types import JsonObject


async def _write_seed_history_event(session: AsyncSession, conversation_id: str, turns: JsonValue) -> None:
    await SystemEventStore.add_system_event_part(
        conversation_id,
        "",
        f"se_labhist_{uuid.uuid4().hex}",
        extra_metadata={SEED_HISTORY_METADATA_KEY: turns, "show_in_timeline": False},
        session=session,
    )


def _seed_history_turn(part: ConversationPartData) -> SeedHistoryTurn:
    if part.part_type == "user":
        turn_input = (part.enrichment_data or {}).get(TURN_INPUT_ENRICHMENT_KEY)
        replay = extract_turn_input_content(turn_input) if turn_input is not None else None
        return SeedHistoryTurn.model_validate(
            {"role": "user", "content": replay if replay is not None else part.content, "started_at": part.started_at}
        )
    if part.part_type == AGENT_TEXT_PART_TYPE:
        return SeedHistoryTurn(role="assistant", content=part.content, started_at=None)
    raise ValueError(f"Seed history holds only user and assistant turns, not {part.part_type!r}")


async def write_seed_history(
    session: AsyncSession, conversation_id: str, turns: Sequence[ConversationPartData]
) -> None:
    """Open a new candidate conversation with the source chat's prior turns, in order, as its history."""
    if turns:
        await _write_seed_history_event(
            session,
            conversation_id,
            SEED_HISTORY_TURNS.dump_python([_seed_history_turn(part) for part in turns], mode="json"),
        )


async def _copy_seed_history(session: AsyncSession, from_conversation_id: str, to_conversation_id: str) -> None:
    events = [
        part
        for part in await ConversationService.get_conversation_parts(
            from_conversation_id, part_type=SYSTEM_EVENT_PART_TYPE, session=session
        )
        if SEED_HISTORY_METADATA_KEY in (part.extra_metadata or {})
    ]
    if len(events) > 1:
        raise ValueError("A candidate conversation holds at most one seed history")
    if events:
        await _write_seed_history_event(
            session, to_conversation_id, events[0].extra_metadata[SEED_HISTORY_METADATA_KEY]
        )


class AgentLabCandidateConflict(ValueError):
    """The caller's candidate/message snapshot no longer owns this write."""


class AgentLabCandidateLocked(AgentLabCandidateConflict):
    """The candidate's lane was dispatched, so its slot can no longer be replaced or removed."""


async def lock_candidate_configuration(session: AsyncSession, conversation: ConversationData) -> ConversationData:
    """Serialize structural edits and prompt admission against the same configuration snapshot."""
    parent = await session.scalar(select(Conversation).where(Conversation.id == conversation.id).with_for_update())
    if parent is None:
        raise AgentLabCandidateConflict("Experiment changed. Refresh it before changing candidates.")
    parent_data = row_mapping.conversation_to_data(parent)
    if (
        parent_data.metadata.get("agent_lab") != conversation.metadata["agent_lab"]
        or parent_data.owner_user_id != conversation.owner_user_id
        or parent_data.origin_type != AGENT_LAB_ORIGIN_TYPE
    ):
        raise AgentLabCandidateConflict("Experiment changed. Refresh it before changing candidates.")
    return parent_data


async def lock_candidate_child(
    session: AsyncSession, parent: ConversationData, *, candidate_id: str, conversation_id: str
) -> ConversationData:
    """Lock a candidate's child conversation and require that it still belongs to this slot of ``parent``."""
    child_row = await session.scalar(select(Conversation).where(Conversation.id == conversation_id).with_for_update())
    child = None if child_row is None else row_mapping.conversation_to_data(child_row)
    if (
        child is None
        or child.owner_user_id != parent.owner_user_id
        or agent_lab_candidate_experiment_id(child) != parent.id
        or child.metadata["agent_lab"]["candidate_id"] != candidate_id
    ):
        raise AgentLabCandidateConflict("Candidate conversation changed. Refresh the experiment.")
    return child


async def _lane_was_dispatched(session: AsyncSession, conversation_id: str, message_ids: Sequence[str]) -> bool:
    run = await session.scalar(
        select(ConversationRun.id).where(ConversationRun.conversation_id == conversation_id).limit(1)
    )
    if run is not None:
        return True
    job_ids = [agent_lab_lane_job_id(conversation_id, message_id) for message_id in message_ids]
    return (
        job_ids != [] and await session.scalar(select(BatchJob.id).where(BatchJob.id.in_(job_ids)).limit(1)) is not None
    )


async def commit_candidate_change(
    conversation: ConversationData,
    *,
    metadata: JsonObject,
    message_parts: Sequence[ConversationPartData] | None = None,
    responses: list[JsonObject] | None = None,
    new_candidate: JsonObject | None = None,
    replacement: JsonObject | None = None,
    removed: JsonObject | None = None,
    seed_history_conversation_id: str | None = None,
    session: AsyncSession | None = None,
) -> ConversationData:
    """CAS the parent, optional linked child and seed responses in one commit.

    Configuration-only overrides omit message_parts: they govern later runs and
    remain editable after prompts. Structural changes supply the full pre-run
    snapshot so a prompt that wins the parent lock prevents structural edits.

    A caller that passes ``session`` owns the commit, and with it the post-commit outbox kick and stream
    notification: this function runs them only for the transaction it owns.
    """
    if sum(value is not None for value in (new_candidate, replacement, removed)) > 1:
        raise ValueError("One candidate child operation is permitted per write")
    db = await get_database()
    cleanup = None
    async with write_scope(db, session) as write_session:
        parent_data = await lock_candidate_configuration(write_session, conversation)
        parts = []
        if message_parts is not None:
            parts = list(
                (
                    await write_session.scalars(
                        select(ConversationPart)
                        .where(
                            ConversationPart.conversation_id == conversation.id,
                            ConversationPart.part_type == "system_event",
                            ConversationPart.extra_metadata.contains({"agent_lab_event": "message"}),
                            ConversationPart.replaced_at.is_(None),
                        )
                        .limit(2)
                        .with_for_update()
                    )
                ).all()
            )
            expected = {part.id: part.extra_metadata for part in message_parts}
            if {part.id: part.extra_metadata for part in parts} != expected:
                raise AgentLabCandidateConflict("Experiment prompts changed. Refresh it before changing candidates.")
        next_payload = dict(metadata["agent_lab"])
        if new_candidate is not None:
            child = await ConversationService.create_conversation(
                owner_user_id=parent_data.owner_user_id,
                title=f"{parent_data.title} - {new_candidate['display_name']}",
                agent_id=new_candidate["agent_id"],
                origin_type=AGENT_LAB_ORIGIN_TYPE,
                origin_id=f"{AGENT_LAB_ORIGIN_TYPE}:{uuid.uuid4().hex}",
                metadata={"agent_lab": {"experiment_id": parent_data.id, "candidate_id": new_candidate["id"]}},
                scope_partition_key=parent_data.scope_partition_key,
                session=write_session,
            )
            if seed_history_conversation_id is not None:
                await _copy_seed_history(write_session, seed_history_conversation_id, child.id)
            next_payload["candidates"] = [*next_payload["candidates"], {**new_candidate, "conversation_id": child.id}]
        changed_child = replacement if replacement is not None else removed
        if changed_child is not None:
            child_data = await lock_candidate_child(
                write_session,
                parent_data,
                candidate_id=changed_child["id"],
                conversation_id=changed_child["conversation_id"],
            )
            lane_message_ids = [
                response["message_id"]
                for part in parts
                for response in part.extra_metadata["responses"]
                if response["candidate_id"] == changed_child["id"]
            ]
            if await _lane_was_dispatched(write_session, child_data.id, lane_message_ids):
                raise AgentLabCandidateLocked(
                    "This candidate has already been started, so it can no longer be replaced or removed. "
                    "Start a new experiment to compare a different configuration."
                )
            if replacement is not None:
                await write_session.execute(
                    update(Conversation)
                    .where(Conversation.id == child_data.id)
                    .values(agent_id=replacement["agent_id"], updated_at=utc_now_aware())
                )
            else:
                await write_session.execute(delete(Conversation).where(Conversation.id == child_data.id))
                payload = {"conversation_ids": [child_data.id]}
                cleanup = (
                    await enqueue_outbox_in_session(write_session, HANDLER_CLEANUP_DELETED_CONVERSATIONS, payload),
                    payload,
                )
        if responses is not None:
            if len(parts) != 1:
                raise AgentLabCandidateConflict("The seed prompt is unavailable. Refresh the experiment.")
            await write_session.execute(
                update(ConversationPart)
                .where(ConversationPart.id == parts[0].id)
                .values(extra_metadata={**cast(dict[str, Any], parts[0].extra_metadata), "responses": responses})
            )
        values: dict[str, Any] = {
            "extra_metadata": {**parent_data.metadata, "agent_lab": next_payload},
            "updated_at": utc_now_aware(),
        }
        if responses is not None:
            values.update(
                replay_version=Conversation.replay_version + 1, structural_version=Conversation.structural_version + 1
            )
        updated_row = await write_session.scalar(
            update(Conversation)
            .where(Conversation.id == parent_data.id)
            .values(**values)
            .returning(Conversation)
            .execution_options(populate_existing=True)
        )
        updated = row_mapping.conversation_to_data(updated_row)
    if session is not None:
        return updated
    if cleanup is not None:
        await schedule_outbox_apply(cleanup[0], HANDLER_CLEANUP_DELETED_CONVERSATIONS, cleanup[1])
    if responses is not None:
        await notify_conversation_stream_changed(conversation.id)
    return updated
