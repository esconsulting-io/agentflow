"""Shared accepted-frame continuation and root stream ownership for foreground recovery."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import fields
from typing import TYPE_CHECKING, Any, cast

import sqlalchemy as sa

from agentflow_core import conversation_part_store
from agentflow_core.agents.agent import Agent
from agentflow_core.agents.agent_build_snapshot import load_agent_build_snapshot
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.cancellation import cancel_call, deregister_call, owned_call_cancellation_outcome
from agentflow_core.context.call_registration import register_call
from agentflow_core.conversations.foreground_approval_wait import is_foreground_approval_event
from agentflow_core.database.connection import get_database, tenant_session_scope
from agentflow_core.database.job_control.root_turn_authority import current_root_turn
from agentflow_core.database.migration_models import ConversationPart
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.model_requests.message_seq import SEQ_KEY
from agentflow_core.models.call_overrides import LLM_CALL_OVERRIDES_ADAPTER
from agentflow_core.models.executable import Event
from agentflow_core.streaming.run_event_journal import RunEventJournal
from agentflow_core.tools.foreground_approvals import (
    AgentApprovalContinuation,
    foreground_agent_resume_budget,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class _JournalSink:
    def __init__(self, journal: RunEventJournal | None, *, trace: bool):
        self.journal, self.trace = journal, trace
        self.parked = False

    async def publish(self, event: Any) -> None:
        self.parked = self.parked or is_foreground_approval_event(event)
        if self.journal is not None:
            await self.journal.publish(event, include_trace_phases=self.trace)

    async def finish(self) -> None:
        lease = current_root_turn()
        if lease is not None and lease.preserved_for_recovery:
            return
        if self.journal is not None:
            if self.parked:
                await self.journal.suspend()
            else:
                await self.journal.finish()


@asynccontextmanager
async def _resumed_root_cancellation(root_call_id: str, *, tenant_id: str, user_id: str):
    token = await register_call(root_call_id, tenant=tenant_id, user_id=user_id, require_distributed=True)
    try:
        # A Stop addressed to this immutable run remains binding after the dead
        # producer's registry generation is replaced. Do not generalize this to
        # unrelated/reused ordinary call registrations.
        outcome = await owned_call_cancellation_outcome(root_call_id, tenant=tenant_id, user_id=user_id)
        if outcome is not None:
            await cancel_call(root_call_id, tenant=tenant_id, user_id=user_id, terminal_outcome=outcome)
        yield token
    finally:
        await deregister_call(root_call_id)


async def _require_accepted_agent_frames(cursor: AgentApprovalContinuation) -> dict[str, Agent]:
    """Read the complete accepted authority once, using the normal three-query build snapshot."""

    frames = []
    current = cursor
    while current is not None:
        frames.append(current)
        current = current.parent
    root = frames[-1].invocation
    snapshot = await load_agent_build_snapshot(await get_database(), root.definition.agent_id)
    for accepted in frames:
        frame = accepted.invocation
        definition = snapshot.configs.get(frame.definition.agent_id)
        direct_by_owner = {
            owner: dict(snapshot.assignments[owner].tool_fingerprints) if owner in snapshot.assignments else {}
            for owner in set(frame.tool_assignment_owners.values())
        }
        children = {
            relation.child_name: (relation.child_id, relation.fingerprint)
            for relation in snapshot.relationships.get(frame.definition.agent_id, ())
        }
        if (
            definition is None
            or not definition.available
            or definition.revision != frame.definition.revision
            or any(
                direct_by_owner[frame.tool_assignment_owners[name]].get(name) != fingerprint
                for name, fingerprint in frame.tool_fingerprints.items()
            )
            or any(
                children.get(name) != (child_id, frame.sub_agent_fingerprints[child_id])
                for name, child_id in frame.sub_agent_ids.items()
            )
        ):
            raise PermissionError("Foreground approval's accepted agent definition or authority changed")
    agent = await AgentFactory.create_from_db(root.definition.agent_id, _snapshot=snapshot)
    agents = {root.definition.agent_id: agent}
    for accepted in reversed(frames[:-1]):
        frame = accepted.invocation
        child = next(
            (child for child in agent.sub_agents.values() if child.config.id == frame.definition.agent_id), None
        )
        if child is None:
            raise PermissionError("Foreground approval's accepted child is unavailable")
        agents[frame.definition.agent_id] = child
        agent = child
    return agents


async def _resume_accepted_agent_frame(
    *,
    agent: Agent,
    cursor: AgentApprovalContinuation,
    message_id: str,
    persist_trace_phases: bool,
    conversation_id: str,
    root_call_id: str,
    user_id: str,
    budget: Any,
    cancellation_token: Any,
) -> AsyncGenerator[Event, None]:
    frame = cursor.invocation
    await _require_current_user_turn(conversation_id, cursor.user_message_seq)
    history = await agent._rebuild_llm_history_from_parts(
        conversation_id, parent_call_id=frame.call_id if frame.parent_call_id is not None else None
    )

    inputs = [row for row in history if row.get("role") == "user" and row.get(SEQ_KEY) == frame.input_seq]
    if len(inputs) != 1:
        raise PermissionError("Foreground continuation lost its exact accepted input")
    # Reload the original row rather than re-extracting the delegated tool envelope.

    async with tenant_session_scope(None) as session:
        original = (
            await session.execute(
                sa.select(ConversationPart.content, ConversationPart.started_at).where(
                    ConversationPart.conversation_id == conversation_id,
                    ConversationPart.seq == frame.input_seq,
                    ConversationPart.part_type == "user",
                    ConversationPart.parent_call_id.is_(None)
                    if frame.parent_call_id is None
                    else ConversationPart.parent_call_id == frame.call_id,
                    ConversationPart.replaced_at.is_(None),
                )
            )
        ).one_or_none()
    if original is None or not isinstance(original.content, str):
        raise PermissionError("Foreground continuation lost its canonical input row")
    request_context = RuntimeContext.from_payload(cursor.request_context)
    request_context.budget_context = budget
    request_context.recovered_user_message_seq = frame.input_seq
    params = LLM_CALL_OVERRIDES_ADAPTER.validate_python(cursor.parameters)
    seq = await conversation_part_store.reserve_conversation_part_seq_block(conversation_id)
    events = cast(
        AsyncGenerator[Event, None],
        agent.run(
            input=original.content,
            user_id=user_id,
            call_id=frame.call_id,
            parent_call_id=frame.parent_call_id,
            root_call_id=root_call_id,
            conversation_id=conversation_id,
            message_id=message_id,
            stream=True,
            cancellation_token=cancellation_token,
            conversation_history=history,
            history_preloaded=True,
            request_context=request_context,
            initial_seq=seq,
            seq_block_end=seq + conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE,
            user_turn_started_at=original.started_at,
            persist_trace_phases=persist_trace_phases,
            selected_tools=cursor.selected_tools,
            depth=frame.depth,
            is_blocking_sub_agent=frame.parent_call_id is not None,
            **{item.name: getattr(params, item.name) for item in fields(params)},
        ),
    )
    try:
        while True:
            try:
                with foreground_agent_resume_budget(
                    cursor,
                    root_call_id=root_call_id,
                ):
                    event = await anext(events)
            except StopAsyncIteration:
                return
            yield event
    finally:
        with foreground_agent_resume_budget(
            cursor,
            root_call_id=root_call_id,
        ):
            await events.aclose()


async def _require_current_user_turn(
    conversation_id: str, user_seq: int, *, session: AsyncSession | None = None
) -> None:
    """An intervening foreground input requires a separately designed continuation merge."""

    async with tenant_session_scope(session) as scoped:
        latest = await scoped.scalar(
            sa.select(sa.func.max(ConversationPart.seq)).where(
                ConversationPart.conversation_id == conversation_id,
                ConversationPart.part_type == "user",
                ConversationPart.parent_call_id.is_(None),
                ConversationPart.replaced_at.is_(None),
            )
        )
    if latest != user_seq:
        raise PermissionError("Foreground approval no longer owns the latest accepted user turn")
