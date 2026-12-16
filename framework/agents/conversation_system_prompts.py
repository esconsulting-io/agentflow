"""The system prompt each agent scope of a conversation sends to the model.

A scope's system prompt is rendered on its first request and stored; every later request in the conversation
sends the stored bytes. Concurrent first requests (sibling sub-agent calls) may both render, and the first stored
prompt wins for both.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import json
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa

from framework.conversation_management.conversation_service import ConversationService
from framework.database.base import PromptBlockDefinition
from framework.database.connection import tenant_session_scope, tenant_write_scope
from framework.database.proposed_assignments import proposed_setup_sha256
from framework.execution.runtime_context import StoredSystemPrompt
from framework.execution.runtime_partition import PersonalScopePartitionRequired, current_personal_scope_partition
from framework.memory_policy import MemoryPolicy
from framework.models.system_prompt_provenance import SystemPromptProvenance, SystemPromptUse
from framework.prompts.block_selection import filter_db_prompt_blocks_for_agent, registered_prompt_block_overrides
from framework.prompts.catalog import (
    build_prompt_block_catalog,
    default_prompt_block_ids,
    managed_system_block_names,
    project_prompt_block_ids,
)
from framework.prompts.company_context_deltas import COMPANY_CONTEXT_NAMES, COMPANY_CONTEXT_PROTOCOL
from framework.utils.json_types import JsonObject

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

_SELECT_STORED = sa.text(
    "SELECT content, cache_breakpoint_offsets, block_names, provenance, scope_key FROM conversation_system_prompts "
    "WHERE conversation_id = :conversation_id AND scope_key = :scope_key"
)


def _stored(row: Any) -> StoredSystemPrompt:
    return StoredSystemPrompt(
        row.content,
        tuple(row.cache_breakpoint_offsets),
        tuple(row.block_names),
        SystemPromptProvenance.model_validate(row.provenance) if row.provenance is not None else None,
        row.scope_key,
    )


def request_scope_digest(
    *,
    knowledge_bases: list[str] | None,
    skills: list[str] | None,
    artifacts: list[str] | None,
    bound_tools: frozenset[str] | None,
    retrieval_mode: str | None,
    goal_mode_active: bool,
    system_prompt_blocks: list[JsonObject],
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
    if (setup_sha256 := proposed_setup_sha256()) is not None:
        payload["proposed_setup_sha256"] = setup_sha256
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


def memory_access_digest(policy: MemoryPolicy, withdrawal_revision: str | None = None) -> str:
    """Identify the personal namespace and core memories permitted in the system message."""
    try:
        namespace = ("partition", current_personal_scope_partition())
    except PersonalScopePartitionRequired:
        namespace = ("unavailable", None)
    return hashlib.sha256(
        json.dumps([namespace, policy.include_user_core, policy.include_agent_core, withdrawal_revision]).encode()
    ).hexdigest()


async def core_memory_withdrawal_revision(
    *, user_id: str | None, agent_id: str | None, policy: MemoryPolicy, session: AsyncSession | None = None
) -> str:
    """Capture before rendering: additions do not invalidate an existing frozen prefix."""
    try:
        partition = current_personal_scope_partition()
    except PersonalScopePartitionRequired:
        return "unavailable"
    if not user_id or not (policy.include_user_core or (policy.include_agent_core and agent_id)):
        return "disabled"
    async with tenant_session_scope(session) as read_session:
        rows = (
            await read_session.execute(
                sa.text("""
            SELECT scope, COALESCE(w.revision, 0) AS revision
            FROM (VALUES ('user'::text, NULL::text, CAST(:include_user AS boolean)),
                         ('agent'::text, CAST(:agent_id AS text), CAST(:include_agent AS boolean)))
                AS s(scope, agent_id, enabled)
            LEFT JOIN core_memory_withdrawals w ON w.scope_key =
                core_memory_scope_key(:user_id, :partition, s.scope, s.agent_id)
            WHERE enabled ORDER BY scope
        """),
                {
                    "user_id": user_id,
                    "partition": partition,
                    "agent_id": agent_id,
                    "include_user": policy.include_user_core,
                    "include_agent": policy.include_agent_core and bool(agent_id),
                },
            )
        ).all()
    return hashlib.sha256(json.dumps([tuple(row) for row in rows]).encode()).hexdigest()


PROMPT_CONFIGURATION_COMPONENT = "prompt_configuration:definitions"


def prompt_configuration_digest(
    agent: Any, *, prompt_config: JsonObject | None, db_prompt_blocks: list[PromptBlockDefinition]
) -> str:
    """Fingerprint selected system definitions, not their changing runtime data."""
    rows = filter_db_prompt_blocks_for_agent(
        db_prompt_blocks,
        agent.name,
        owner_agent_id=agent._db_agent_id,
        include_unavailable=True,
        include_all_dynamic_overrides=False,
    )
    catalog = build_prompt_block_catalog(
        agent_name=agent.name,
        role=agent.role,
        prompt_block_overrides=registered_prompt_block_overrides(rows),
        db_prompt_blocks=rows,
    )
    selected = (
        project_prompt_block_ids(catalog, prompt_config["block_ids"])
        if prompt_config is not None and "block_ids" in prompt_config
        else default_prompt_block_ids(catalog, agent_name=agent.name)
    )
    items = {item.id: item for item in catalog}
    definitions = [
        {
            "name": name,
            "type": item.block_type,
            "body": item.body,
            "available": item.available,
            "mode": item.mode,
            "scope": item.scope,
            "owner_agent_id": item.owner_agent_id,
            "owner_scope": item.owner_scope,
        }
        for name in selected
        if (item := items[name]).message == "system"
    ]

    if managed_system_block_names(
        agent_name=agent.name,
        role=agent.role,
        prompt_config=prompt_config,
        overrides=registered_prompt_block_overrides(rows),
        db_blocks=rows,
        candidates=COMPANY_CONTEXT_NAMES,
    ):
        # Re-attest pre-protocol prefixes once; company edits then retain that frozen prefix.
        definitions.append({"dynamic_context_protocol": COMPANY_CONTEXT_PROTOCOL})
    # The invocation overlay states the configured turn limit, so a changed limit renders a new frozen prompt.
    definitions.append({"turn_limit": agent.config.max_turns})
    return hashlib.sha256(json.dumps(definitions, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def system_prompt_scope(
    agent: Any,
    *,
    delegated: bool,
    user_id: str | None,
    request_scope: str | None,
    memory_policy: MemoryPolicy,
    withdrawal_revision: str | None = None,
    configuration_digest: str | None = None,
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
        key=ConversationService.scoped_state_key(
            f"{kind}:{agent_key}:{user_id}:{request_scope}:{memory_access_digest(memory_policy, withdrawal_revision)}"
            f":{configuration_digest}"
        ),
        user_id=user_id,
        agent_key=agent_key,
        delegated=delegated,
    )


async def load_conversation_system_prompt(
    conversation_id: str, scope: SystemPromptScope, *, session: AsyncSession | None = None
) -> StoredSystemPrompt | None:
    """Return the stored system prompt for one conversation scope, or ``None`` before its first request."""
    async with tenant_session_scope(session) as read_session:
        row = (
            await read_session.execute(_SELECT_STORED, {"conversation_id": conversation_id, "scope_key": scope.key})
        ).first()
    return _stored(row) if row is not None else None


async def load_latest_root_system_prompt(
    conversation_id: str,
    *,
    user_id: str | None,
    agent: Any,
    memory_policy: MemoryPolicy,
    withdrawal_revision: str | None = None,
    configuration_digest: str | None = None,
    session: AsyncSession | None = None,
) -> StoredSystemPrompt | None:
    """Return the root prompt this user and agent stored most recently in the conversation, or ``None``.

    Root runs without the chat request's scope (unattended wakes, follow-ups, background completions) send it, so a
    conversation's prompt does not change on those runs either.
    """
    if not isinstance(user_id, str) or not user_id:
        raise ValueError("A conversation run requires the acting user id")
    async with tenant_session_scope(session) as read_session:
        row = (
            await read_session.execute(
                sa.text(
                    "SELECT content, cache_breakpoint_offsets, block_names, provenance, scope_key "
                    "FROM conversation_system_prompts "
                    "WHERE conversation_id = :conversation_id AND user_id = :user_id AND agent_key = :agent_key "
                    "AND NOT delegated ORDER BY created_at DESC LIMIT 1"
                ),
                {"conversation_id": conversation_id, "user_id": user_id, "agent_key": system_prompt_agent_key(agent)},
            )
        ).first()
    if row is None:
        return None
    stored = _stored(row)
    # Old receipts cannot attest which namespace or memory permissions produced the frozen bytes.
    if stored.provenance is None or stored.provenance.memory_access_sha256 != memory_access_digest(
        memory_policy, withdrawal_revision
    ):
        return None
    if configuration_digest is not None and not any(
        component.name == PROMPT_CONFIGURATION_COMPONENT
        and component.layer == "runtime"
        and component.sha256 == configuration_digest
        for component in stored.provenance.components
    ):
        return None
    return stored


async def store_conversation_system_prompt(
    conversation_id: str, scope: SystemPromptScope, prompt: StoredSystemPrompt, *, session: AsyncSession | None = None
) -> StoredSystemPrompt:
    """Store a scope's first rendered system prompt and return the stored one.

    When another request stored the scope's prompt first, that prompt is returned unchanged.
    """
    params = {"conversation_id": conversation_id, "scope_key": scope.key}
    async with tenant_write_scope(session) as write_session:
        await write_session.execute(
            sa.text(
                """
                INSERT INTO conversation_system_prompts
                    (conversation_id, scope_key, user_id, agent_key, delegated, content, cache_breakpoint_offsets,
                     block_names, provenance)
                VALUES (:conversation_id, :scope_key, :user_id, :agent_key, :delegated, :content,
                        CAST(:offsets AS jsonb), CAST(:block_names AS jsonb), CAST(:provenance AS jsonb))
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
                "provenance": prompt.provenance.model_dump_json() if prompt.provenance is not None else None,
            },
        )
        # A separate statement reads with a fresh snapshot, so it also sees a row a concurrent request committed.
        row = (await write_session.execute(_SELECT_STORED, params)).one()
    return _stored(row)


async def record_system_prompt_use(
    *,
    conversation_id: str,
    call_id: str,
    message_id: str,
    agent_id: str,
    agent_key: str,
    user_id: str,
    scope_key: str,
    session: AsyncSession | None = None,
) -> None:
    """Link an exact root execution to its frozen winner before sending it to the provider."""
    async with tenant_write_scope(session) as write_session:
        row = await write_session.execute(
            sa.text("""
            INSERT INTO conversation_system_prompt_uses
                (conversation_id, call_id, message_id, agent_id, user_id, scope_key)
            SELECT conversation_id, :call_id, :message_id, :agent_id, user_id, scope_key
            FROM conversation_system_prompts
            WHERE conversation_id=:conversation_id AND scope_key=:scope_key
                AND user_id=:user_id AND agent_key=:agent_key AND NOT delegated
            ON CONFLICT (conversation_id, call_id) DO UPDATE SET call_id=EXCLUDED.call_id
            WHERE conversation_system_prompt_uses.message_id=EXCLUDED.message_id
                AND conversation_system_prompt_uses.scope_key=EXCLUDED.scope_key
                AND conversation_system_prompt_uses.agent_id=EXCLUDED.agent_id
                AND conversation_system_prompt_uses.user_id=EXCLUDED.user_id
            RETURNING call_id
        """),
            {
                "conversation_id": conversation_id,
                "call_id": call_id,
                "message_id": message_id,
                "agent_id": agent_id,
                "user_id": user_id,
                "agent_key": agent_key,
                "scope_key": scope_key,
            },
        )
        if row.first() is None:
            raise ValueError("Frozen prompt use does not identify an unrecorded root execution")


async def get_system_prompt_uses(
    conversation_ids: Sequence[str], *, message_ids: Sequence[str] | None = None, session: AsyncSession | None = None
) -> dict[str, list[SystemPromptUse]]:
    """Read content-free root receipts for a bounded set of already-authorized conversations in one query."""
    if not conversation_ids or message_ids == []:
        return {}
    async with tenant_session_scope(session) as read_session:
        rows = await read_session.execute(
            sa.text("""
            SELECT u.conversation_id, u.scope_key, u.call_id, u.message_id, u.agent_id, p.provenance
            FROM conversation_system_prompt_uses u
            JOIN conversation_system_prompts p USING (conversation_id, scope_key)
            JOIN conversations c ON c.id=u.conversation_id
            WHERE u.conversation_id=ANY(:conversation_ids) AND NOT p.delegated
                AND p.user_id=u.user_id AND c.owner_user_id=u.user_id
                AND (CAST(:message_ids AS varchar[]) IS NULL OR u.message_id=ANY(CAST(:message_ids AS varchar[])))
            ORDER BY u.conversation_id, u.message_id, u.call_id
        """),
            {
                "conversation_ids": list(dict.fromkeys(conversation_ids)),
                "message_ids": list(dict.fromkeys(message_ids)) if message_ids is not None else None,
            },
        )
        result: dict[str, list[SystemPromptUse]] = {}
        for row in rows:
            result.setdefault(row.conversation_id, []).append(
                SystemPromptUse(
                    scope_key=row.scope_key,
                    call_id=row.call_id,
                    message_id=row.message_id,
                    agent_id=row.agent_id,
                    provenance=SystemPromptProvenance.model_validate(row.provenance)
                    if row.provenance is not None
                    else None,
                )
            )
    return result
