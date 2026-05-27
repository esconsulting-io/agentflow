"""Shared root-agent follow-up execution helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from framework.context.tool_context import get_tenant_context
from framework.logging.enhanced_logger import get_logger
from framework.services.conversation_service import ConversationService, is_duplicate_conversation_part_error
from framework.streaming.artifact_parsers import prime_tenant_artifact_types_best_effort
from framework.utils.kwargs_utils import build_call_id

logger = get_logger()


@dataclass(frozen=True)
class AgentFollowUpResult:
    """Result of a hidden-seed follow-up attempt."""

    seed_part_id: str
    skipped: bool


async def remove_seed_part_from_history(
    *,
    conversation_id: str,
    seed_part_id: str,
    history: list[dict[str, Any]],
    history_seq_map: list[int | None],
) -> tuple[list[dict[str, Any]], list[int | None]]:
    """Remove an already-persisted seed part from preloaded history by seq."""
    seed_seq = None
    parts = await ConversationService.get_conversation_parts(conversation_id, parent_call_id=None)
    for part in parts:
        if part.id == seed_part_id:
            seed_seq = part.seq if isinstance(part.seq, int) else None
            break

    if seed_seq is None or len(history) != len(history_seq_map):
        return history, history_seq_map

    filtered = [(message, seq) for message, seq in zip(history, history_seq_map, strict=False) if seq != seed_seq]
    if len(filtered) == len(history):
        return history, history_seq_map
    return [message for message, _seq in filtered], [seq for _message, seq in filtered]


async def trigger_agent_follow_up(
    *,
    conversation_id: str,
    prompt: str,
    seed_part_id: str,
    trigger_type: str,
    trigger_display: str,
    call_id_prefix: str,
    extra_metadata: dict[str, Any] | None = None,
    run_on_duplicate_seed: bool = False,
    run_kwargs: dict[str, Any] | None = None,
) -> AgentFollowUpResult:
    """Persist a hidden user seed and run the conversation's root agent.

    The history is rebuilt before inserting the hidden seed because
    ``Agent.run(input=...)`` appends ``input`` during normal run preparation.
    Rebuilding after the insert would show the synthetic user prompt to the LLM
    twice.
    """
    conversation = await ConversationService.get_conversation(conversation_id)
    if not conversation or not conversation.agent_id:
        raise ValueError(f"Conversation '{conversation_id}' is missing an agent_id required for follow-up.")

    from framework.agents.agent import Agent

    history, history_seq_map = await Agent._rebuild_llm_history_from_parts(
        conversation_id,
        parent_call_id=None,
        include_seq_map=True,
    )
    initial_seq = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=2)
    metadata = {
        "ui_hidden": True,
        "trigger_type": trigger_type,
        "trigger_display": trigger_display,
    }
    if extra_metadata:
        metadata.update(extra_metadata)

    try:
        await ConversationService.add_user_message_part(
            conversation_id=conversation_id,
            content=prompt,
            seq=initial_seq,
            part_id=seed_part_id,
            extra_metadata=metadata,
        )
    except Exception as exc:
        if not is_duplicate_conversation_part_error(exc):
            raise
        logger.info(
            "Follow-up seed part already exists",
            data={
                "conversation_id": conversation_id,
                "seed_part_id": seed_part_id,
                "trigger_type": trigger_type,
                "continuing": run_on_duplicate_seed,
            },
        )
        if not run_on_duplicate_seed:
            return AgentFollowUpResult(seed_part_id=seed_part_id, skipped=True)
        history, history_seq_map = await remove_seed_part_from_history(
            conversation_id=conversation_id,
            seed_part_id=seed_part_id,
            history=history,
            history_seq_map=history_seq_map,
        )

    from framework.agents.agent_factory import AgentFactory

    tenant_id, _user_id = get_tenant_context()
    if tenant_id:
        await prime_tenant_artifact_types_best_effort(tenant_id)

    agent = await AgentFactory.create_from_db(conversation.agent_id)
    run_options = dict(run_kwargs or {})
    run_options["conversation_history_seq_map"] = history_seq_map
    run_options["history_preloaded"] = True
    event_stream = agent.run(
        input=prompt,
        stream=False,
        verbose=False,
        call_id=build_call_id(call_id_prefix),
        conversation_id=conversation_id,
        message_id=seed_part_id,
        conversation_history=history,
        initial_seq=initial_seq + 1,
        **run_options,
    )
    async for _event in event_stream:
        pass

    return AgentFollowUpResult(seed_part_id=seed_part_id, skipped=False)


__all__ = ["AgentFollowUpResult", "remove_seed_part_from_history", "trigger_agent_follow_up"]
