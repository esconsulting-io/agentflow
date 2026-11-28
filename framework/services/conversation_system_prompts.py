"""The system prompt each agent scope of a conversation sends to the model.

A scope's system prompt is rendered on its first request and stored; every later request in the conversation
sends the stored bytes. Concurrent first requests (sibling sub-agent calls) may both render, and the first stored
prompt wins for both.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any

import sqlalchemy as sa

from framework.database.connection import get_async_session
from framework.execution.runtime_context import StoredSystemPrompt
from framework.services.conversation_service import ConversationService

_SELECT_STORED = sa.text(
    "SELECT content, cache_breakpoint_offsets, block_names FROM conversation_system_prompts "
    "WHERE conversation_id = :conversation_id AND scope_key = :scope_key"
)


def _stored(row: Any) -> StoredSystemPrompt:
    return StoredSystemPrompt(row.content, tuple(row.cache_breakpoint_offsets), tuple(row.block_names))


def request_scope_digest(
    *,
    knowledge_bases: list[str] | None,
    skills: list[str] | None,
    artifacts: list[str] | None,
    bound_tools: frozenset[str] | None,
    retrieval_mode: str | None,
    goal_mode_active: bool,
    system_prompt_blocks: list[dict[str, Any]],
) -> str:
    """Fingerprint of everything a request selects that its system prompt renders.

    The KB, skill and artifact listings, the tool-gated guidance and the caller's system-placed prompt blocks all
    follow these inputs: the request's KB, skill and artifact selection, its bound tools (``None`` when the request
    binds the agent's full catalog), its retrieval mode (which decides the KB retrieval tools), whether a goal is
    active (goal mode adds the goal skill and tools) and its system-placed blocks.
    A request that changes any of them gets a system prompt of its own; requests that repeat them share one.
    ``None`` (the agent's defaults) and an empty list are distinct selections.
    """
    payload = {
        "knowledge_bases": knowledge_bases,
        "skills": skills,
        "artifacts": artifacts,
        "bound_tools": None if bound_tools is None else sorted(bound_tools),
        "retrieval_mode": retrieval_mode,
        "goal_mode_active": goal_mode_active,
        "system_prompt_blocks": system_prompt_blocks,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SystemPromptScope:
    """One stored-prompt scope of a conversation: its key and the user, agent and kind it belongs to."""

    key: str
    user_id: str
    agent_key: str
    delegated: bool


def system_prompt_agent_key(agent: Any) -> str:
    """The agent a stored prompt belongs to: its durable identity and name."""
    return f"{agent._db_agent_id or agent.config.id or agent.name}:{agent.name}"


def system_prompt_scope(
    agent: Any, *, delegated: bool, user_id: str | None, request_scope: str | None
) -> SystemPromptScope:
    """One agent's system-prompt scope within a conversation.

    One scope per root or sub-agent, acting user and request selection (``request_scope_digest``). The prompt
    carries the acting user's identity, memory and private catalog listings, so every participant of a shared
    conversation has scopes of their own.
    """
    if not isinstance(user_id, str) or not user_id:
        raise ValueError("A conversation system prompt scope requires the acting user id")
    if not isinstance(request_scope, str) or not request_scope:
        raise ValueError("A conversation system prompt scope requires the request's scope digest")
    agent_key = system_prompt_agent_key(agent)
    kind = "sub_agent" if delegated else "root"
    return SystemPromptScope(
        key=ConversationService.scoped_state_key(f"{kind}:{agent_key}:{user_id}:{request_scope}"),
        user_id=user_id,
        agent_key=agent_key,
        delegated=delegated,
    )


async def load_conversation_system_prompt(conversation_id: str, scope: SystemPromptScope) -> StoredSystemPrompt | None:
    """Return the stored system prompt for one conversation scope, or ``None`` before its first request."""
    async with get_async_session() as session:
        row = (
            await session.execute(_SELECT_STORED, {"conversation_id": conversation_id, "scope_key": scope.key})
        ).first()
    return _stored(row) if row is not None else None


async def load_latest_root_system_prompt(
    conversation_id: str, *, user_id: str | None, agent: Any
) -> StoredSystemPrompt | None:
    """Return the root prompt this user and agent stored most recently in the conversation, or ``None``.

    Root runs without the chat request's scope (unattended wakes, follow-ups, background completions) send it, so a
    conversation's prompt does not change on those runs either.
    """
    if not isinstance(user_id, str) or not user_id:
        raise ValueError("A conversation run requires the acting user id")
    async with get_async_session() as session:
        row = (
            await session.execute(
                sa.text(
                    "SELECT content, cache_breakpoint_offsets, block_names FROM conversation_system_prompts "
                    "WHERE conversation_id = :conversation_id AND user_id = :user_id AND agent_key = :agent_key "
                    "AND NOT delegated ORDER BY created_at DESC LIMIT 1"
                ),
                {"conversation_id": conversation_id, "user_id": user_id, "agent_key": system_prompt_agent_key(agent)},
            )
        ).first()
    return _stored(row) if row is not None else None


async def store_conversation_system_prompt(
    conversation_id: str, scope: SystemPromptScope, prompt: StoredSystemPrompt
) -> StoredSystemPrompt:
    """Store a scope's first rendered system prompt and return the stored one.

    When another request stored the scope's prompt first, that prompt is returned unchanged.
    """
    params = {"conversation_id": conversation_id, "scope_key": scope.key}
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text(
                """
                INSERT INTO conversation_system_prompts
                    (conversation_id, scope_key, user_id, agent_key, delegated, content, cache_breakpoint_offsets,
                     block_names)
                VALUES (:conversation_id, :scope_key, :user_id, :agent_key, :delegated, :content,
                        CAST(:offsets AS jsonb), CAST(:block_names AS jsonb))
                ON CONFLICT (conversation_id, scope_key) DO NOTHING
                """
            ),
            {
                **params,
                "user_id": scope.user_id,
                "agent_key": scope.agent_key,
                "delegated": scope.delegated,
                "content": prompt.content,
                "offsets": json.dumps(list(prompt.cache_breakpoint_offsets)),
                "block_names": json.dumps(list(prompt.block_names)),
            },
        )
        # A separate statement reads with a fresh snapshot, so it also sees a row a concurrent request committed.
        row = (await session.execute(_SELECT_STORED, params)).one()
    return _stored(row)
