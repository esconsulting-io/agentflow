"""Sleep-time memory creation — reviews conversations after they settle and updates memory."""

import asyncio
from collections import OrderedDict
import contextlib
from dataclasses import dataclass
from datetime import datetime
import json
import logging
from typing import Any

import redis.exceptions

from config.settings import DEFAULT_TOOL_LLM_MODEL
from framework.context.tool_context import get_tenant_id
from framework.database.base import AGENT_REASONING_PART_TYPE, AGENT_TEXT_PART_TYPE, SYSTEM_EVENT_PART_TYPES
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger
from framework.memory.memory_service import BLOCK_SIZE_LIMITS, Scope
from framework.observability.metrics import safe_increment
from framework.utils.async_tasks import fire_and_forget

logger = get_logger()

_FILTERED_PART_TYPES = frozenset(
    {
        "tool_request",
        "tool_response",
        "sub_agent_request",
        "sub_agent_response",
        *SYSTEM_EVENT_PART_TYPES,
        AGENT_REASONING_PART_TYPE,
    }
)
_FILTERED_PART_STATUSES = frozenset({"streaming", "failed_partial", "cancelled_partial"})

_MAX_TRACKED_CONVERSATIONS = 5000

# Monotonic counter per conversation to debounce rapid scheduling (LRU-bounded).
_schedule_counter: OrderedDict[str, int] = OrderedDict()
# Substantive part count at last creation, per conversation (LRU-bounded).
_last_creation_count: OrderedDict[str, int] = OrderedDict()
# Conversations where the agent explicitly wrote Core/Archival memory via the update_memory tool.
_suppressed_conversations: OrderedDict[str, bool] = OrderedDict()

_REDIS_GEN_KEY_PREFIX = "agentflow_sleep_gen:"
_REDIS_GEN_TTL_SEC = 300
_REDIS_LAST_COUNT_PREFIX = "agentflow_sleep_lastcount:"
_REDIS_LAST_COUNT_TTL_SEC = 3600

# Transient Redis failures degrade to the local LRU fallback. ValueError /
# TypeError from int() / str() conversions indicate corrupted Redis values
# (real bugs) and must propagate. OSError covers ConnectionError and
# asyncio.TimeoutError (both OSError subclasses in Python 3.11+).
_REDIS_TRANSIENT_ERRORS = (redis.exceptions.RedisError, OSError)


async def _get_redis() -> Any | None:
    from framework.utils.redis_pool import get_shared_redis

    return await get_shared_redis()


def _lru_touch(od: OrderedDict, key: str, value: Any) -> None:
    """Insert or update *key* in an OrderedDict with LRU eviction."""
    od.pop(key, None)
    while len(od) >= _MAX_TRACKED_CONVERSATIONS:
        od.popitem(last=False)
    od[key] = value


CREATION_DELAY_SECONDS = 30
# One completed user/assistant turn should be enough to review. The debounce,
# supersession check, and last-substantive-count checkpoint still keep this
# from firing repeatedly on the same transcript slice.
MIN_NEW_PARTS = 2

_CREATION_PROMPT = """\
You are maintaining a persistent memory profile for a user of an AI assistant.
This memory carries across all conversations. Review the conversation below and
return the complete updated memory in TWO sections.

Current core memory (always visible to the assistant):
<core_memory>
{current_core}
</core_memory>

Current archival memory (searched per-request, not always visible):
<archival_memory>
{current_archival}
</archival_memory>

Recent conversation:
<conversation>
{conversation}
</conversation>

Return the complete updated memory as JSON with three fields: `unchanged` \
(boolean), `core` (updated core memory string; may be empty when unchanged=true), \
and `archival` (updated archival memory string; may be empty when unchanged=true).

CORE MEMORY contains durable facts the assistant should ALWAYS have in context:
- Communication preferences (format, tone, style)
- Identity (role, team, company, manager, timezone)
- Corrections the user has made (terminology, tools, processes)
- Behavioral patterns the user explicitly states or repeatedly demonstrates
Keep core memory under 20 entries. Every entry should matter on most turns.

ARCHIVAL MEMORY contains specific facts useful when relevant:
- Active projects, deals, accounts, deadlines
- Specific decisions and their rationale
- People mentioned and their relationships
- Time-bound context (current quarter focus, upcoming events)
One fact per line, each starting with "- ". Typically 20-50 entries.

Update rules for BOTH sections:
- ADD facts only when they are stated by the user, are explicit corrections, are
  accepted decisions, or are tool-grounded facts the user relied on.
- DO NOT save assistant speculation, draft content, rejected suggestions,
  secrets, credentials, or one-off operational chatter.
- MERGE overlapping or redundant entries into a single line.
- REMOVE facts contradicted by this conversation.
- REMOVE stale or time-bound facts that are clearly no longer relevant.
- REMOVE trivial details that won't matter in future conversations.
- MOVE entries between sections when appropriate (e.g. a finished project \
leaves archival; a new preference goes to core).
- Aim for the smallest set that captures everything durable and useful.
- PRESERVE DATES on time-bound facts (deadlines, decisions, events). Each \
user turn carries a ``<datetime>`` reminder — keep the relevant date in the \
entry so future turns can still reason about "when" after this compaction.

If nothing should change in either section, set `unchanged` to true."""


_MEMORY_UPDATE_SCHEMA = strict_json_schema(
    "memory_update",
    properties={
        "unchanged": {"type": "boolean"},
        "core": {"type": "string"},
        "archival": {"type": "string"},
    },
    required=["unchanged", "core", "archival"],
)


_CREATION_PROMPT_WITH_AGENT = """\
You are maintaining a persistent memory profile for a user of an AI assistant.
The user is currently interacting with the {agent_label} agent. Memory is split
into TWO scopes and FOUR sections:

USER scope (shared across every agent serving this user):
- USER CORE: durable facts every agent should always see.
- USER ARCHIVAL: specific facts every agent should be able to recall on demand.

AGENT scope (only loaded when {agent_label} is active):
- AGENT CORE: durable facts that only matter when {agent_label} is running.
- AGENT ARCHIVAL: specific facts that only matter when {agent_label} is running.

Review the conversation below and return the complete updated memory for ALL
FOUR sections.

Current USER core (shared, always visible):
<user_core>
{current_user_core}
</user_core>

Current USER archival (shared, searched per-request):
<user_archival>
{current_user_archival}
</user_archival>

Current {agent_label} core (only visible when {agent_label} runs):
<agent_core>
{current_agent_core}
</agent_core>

Current {agent_label} archival (only searchable when {agent_label} runs):
<agent_archival>
{current_agent_archival}
</agent_archival>

Recent conversation:
<conversation>
{conversation}
</conversation>

Return the complete updated memory as JSON with five fields: `unchanged` \
(boolean), `user_core`, `user_archival`, `agent_core`, `agent_archival` (each \
a string; any field may be empty when that section should be left as-is, or \
when `unchanged=true`).

ROUTING — USER vs AGENT scope:
- A fact belongs in USER scope if it would matter to a different agent. \
Examples: communication preferences, identity, role, company, timezone, \
cross-cutting projects, durable corrections.
- A fact belongs in AGENT scope if it is specific to {agent_label}'s domain \
and would be noise (or wrong) for a different agent. Examples: a recurring \
template the user wants {agent_label} to use, an inbox/calendar/CRM \
convention that only applies inside {agent_label}.
- When unsure, prefer USER scope. AGENT scope is a tighter filter; \
over-using it loses the fact in cross-agent contexts.

CORE vs ARCHIVAL (applies to both scopes):
- CORE contains durable facts the assistant should ALWAYS have in context: \
preferences (format, tone, style), identity (role, team, company, manager, \
timezone), corrections, and behavioral patterns the user explicitly states or \
repeatedly demonstrates. Keep each core section under 20 entries — every entry \
should matter on most turns.
- ARCHIVAL contains specific facts useful when relevant: active projects, \
deals, accounts, deadlines, decisions and rationale, people mentioned and \
their relationships, time-bound context. One fact per line, each starting \
with "- ". Typically 20-50 entries per archival section.

Update rules for ALL FOUR sections:
- ADD facts only when they are stated by the user, are explicit corrections, are \
accepted decisions, or are tool-grounded facts the user relied on.
- DO NOT save assistant speculation, draft content, rejected suggestions, \
secrets, credentials, or one-off operational chatter.
- MERGE overlapping or redundant entries into a single line.
- REMOVE facts contradicted by this conversation.
- REMOVE stale or time-bound facts that are clearly no longer relevant.
- REMOVE trivial details that won't matter in future conversations.
- MOVE entries between sections (core/archival) AND between scopes \
(user/agent) when appropriate. A finished project leaves archival; a new \
preference goes to core; a fact that turns out to be {agent_label}-specific \
moves from user to agent scope (and vice versa).
- Aim for the smallest set that captures everything durable and useful.
- PRESERVE DATES on time-bound facts (deadlines, decisions, events). Each \
user turn carries a ``<datetime>`` reminder — keep the relevant date in the \
entry so future turns can still reason about "when" after this compaction.
- DEDUP across scopes: never store the same fact in both USER and AGENT \
scope. Pick the right scope and remove it from the other.

If nothing should change in any section, set `unchanged` to true. If only \
some sections change, return the unchanged sections empty (`""`) and only \
fill in the sections you are rewriting."""


_MEMORY_UPDATE_SCHEMA_WITH_AGENT = strict_json_schema(
    "memory_update_with_agent",
    properties={
        "unchanged": {"type": "boolean"},
        "user_core": {"type": "string"},
        "user_archival": {"type": "string"},
        "agent_core": {"type": "string"},
        "agent_archival": {"type": "string"},
    },
    required=["unchanged", "user_core", "user_archival", "agent_core", "agent_archival"],
)


def suppress_memory_creation(conversation_id: str) -> None:
    """Skip the next sleep-time memory creation for this conversation."""
    _lru_touch(_suppressed_conversations, conversation_id, True)


async def _sync_generation_to_redis(conversation_id: str, local_gen: int) -> int:
    """Sync the local generation counter to Redis for cross-worker coordination.

    The local counter is incremented synchronously in schedule_memory_creation
    to avoid debounce gaps between rapid calls. This function pushes that
    value to Redis (via INCR for atomicity) so other workers see it too.
    Returns the authoritative generation — the Redis value if available,
    otherwise the local value.
    """
    redis = await _get_redis()
    if redis is not None:
        try:
            key = f"{_REDIS_GEN_KEY_PREFIX}{conversation_id}"
            gen = int(await redis.incr(key))
            await redis.expire(key, _REDIS_GEN_TTL_SEC)
            _lru_touch(_schedule_counter, conversation_id, gen)
            return gen
        except _REDIS_TRANSIENT_ERRORS as e:
            logger.debug(f"sleep_time generation bump via Redis failed, using local fallback: {e}")
    return local_gen


async def _read_generation(conversation_id: str) -> int:
    """Read the current generation counter without incrementing."""
    redis = await _get_redis()
    if redis is not None:
        try:
            val = await redis.get(f"{_REDIS_GEN_KEY_PREFIX}{conversation_id}")
            if val is not None:
                return int(val)
        except _REDIS_TRANSIENT_ERRORS as e:
            logger.debug(f"sleep_time generation read via Redis failed, using local fallback: {e}")
    return _schedule_counter.get(conversation_id, 0)


async def _get_last_creation_count(conversation_id: str) -> int:
    redis = await _get_redis()
    if redis is not None:
        try:
            val = await redis.get(f"{_REDIS_LAST_COUNT_PREFIX}{conversation_id}")
            if val is not None:
                return int(val)
        except _REDIS_TRANSIENT_ERRORS as e:
            logger.debug(f"sleep_time last-count read via Redis failed, using local fallback: {e}")
    return _last_creation_count.get(conversation_id, 0)


async def _set_last_creation_count(conversation_id: str, count: int) -> None:
    _lru_touch(_last_creation_count, conversation_id, count)
    redis = await _get_redis()
    if redis is not None:
        with contextlib.suppress(*_REDIS_TRANSIENT_ERRORS):
            await redis.set(
                f"{_REDIS_LAST_COUNT_PREFIX}{conversation_id}",
                str(count),
                ex=_REDIS_LAST_COUNT_TTL_SEC,
            )


async def _resolve_agent_label(db: Any, agent_id: str) -> str:
    """Look up an agent's human-readable name. Falls back to the id on failure.

    The label is only used to format the prompt — a missing or stale name
    must never block sleep-time. Any DB layer error (network blip,
    SQLAlchemy error, missing row) degrades to ``agent_id`` so the LLM
    still gets *some* anchor for the routing rules.
    """
    try:
        agent_data = await db.get_agent(agent_id)
    except Exception as e:  # noqa: BLE001 — label is best-effort; any failure degrades to agent_id
        logger.debug(f"sleep_time agent label lookup failed for {agent_id}: {e}")
        return agent_id
    if agent_data is None:
        return agent_id
    name = getattr(agent_data, "name", None)
    return name if isinstance(name, str) and name else agent_id


def _scope_tag(updated_user: bool, updated_agent: bool) -> str | None:
    """Return the metric tag suffix for which scopes carried writes."""
    if updated_user and updated_agent:
        return "scope:both"
    if updated_user:
        return "scope:user"
    if updated_agent:
        return "scope:agent"
    return None


def schedule_memory_creation(
    conversation_id: str,
    user_id: str,
    tenant_id: str,
    agent_id: str | None = None,
) -> None:
    # Increment the local counter synchronously so rapid back-to-back calls
    # always see an updated value before the background task starts.
    local_gen = _schedule_counter.get(conversation_id, 0) + 1
    _lru_touch(_schedule_counter, conversation_id, local_gen)

    def _outcome(name: str, level: int = logging.INFO, scope_tag: str | None = None, **fields: Any) -> None:
        extra = " ".join(f"{k}={v}" for k, v in fields.items())
        msg = f"sleep_time_memory outcome={name} conversation={conversation_id} user={user_id} {extra}".rstrip()
        logger.log(level, msg)
        # Operators alert on failure outcomes (skipped_malformed,
        # skipped_oversize, skipped_cas_conflict, error). Only tag with
        # tenant when it's set — a literal "tenant:None" string is noisy
        # data in the metric pipeline.
        tags = [f"outcome:{name}"]
        if tenant_id:
            tags.append(f"tenant:{tenant_id}")
        if scope_tag:
            tags.append(scope_tag)
        safe_increment("sleep_time_memory", tags=tags)

    async def _create():
        my_generation = await _sync_generation_to_redis(conversation_id, local_gen)
        await asyncio.sleep(CREATION_DELAY_SECONDS)

        if await _read_generation(conversation_id) != my_generation:
            _outcome("skipped_superseded")
            return

        memory_suppressed = conversation_id in _suppressed_conversations
        if memory_suppressed:
            _suppressed_conversations.pop(conversation_id, None)

        try:
            from framework.context.tool_context import set_full_context
            from framework.database.connection import get_database, set_current_tenant

            set_full_context(bearer_token=None, tenant_id=tenant_id, user_id=user_id)
            set_current_tenant(tenant_id)

            db = await get_database()
            parts = await db.get_conversation_parts(conversation_id)
            if not parts:
                _outcome("skipped_no_parts")
                return

            substantive_count = sum(
                1
                for p in parts
                if p.part_type not in _FILTERED_PART_TYPES
                and getattr(p, "status", None) not in _FILTERED_PART_STATUSES
                and p.content
            )
            last_count = await _get_last_creation_count(conversation_id)
            if substantive_count - last_count < MIN_NEW_PARTS:
                _outcome("skipped_min_parts", new_parts=substantive_count - last_count)
                return

            conversation_text = _format_parts(parts)

            if memory_suppressed:
                await _set_last_creation_count(conversation_id, substantive_count)
                _outcome("skipped_suppressed")
            elif agent_id:
                await _create_with_agent_scope(
                    conversation_id=conversation_id,
                    user_id=user_id,
                    agent_id=agent_id,
                    db=db,
                    conversation_text=conversation_text,
                    substantive_count=substantive_count,
                    outcome=_outcome,
                )
            else:
                await _create_user_only(
                    conversation_id=conversation_id,
                    user_id=user_id,
                    conversation_text=conversation_text,
                    substantive_count=substantive_count,
                    outcome=_outcome,
                )

            await _run_wiki_curation(
                conversation_id=conversation_id,
                user_id=user_id,
                conversation_text=conversation_text,
                outcome=_outcome,
            )
        except (ValueError, TypeError, RuntimeError) as e:
            _outcome("error", level=logging.WARNING, error=repr(str(e)))

    fire_and_forget(_create(), description="sleep-time memory creation")


@dataclass(frozen=True)
class _SleepSection:
    """One memory section the sleep-time LLM rewrites.

    The user-scope path emits 2 sections (``core``, ``archival``); the
    agent-scope path emits 4 (each scope × each block_type). Both paths
    feed the same post-LLM pipeline in :func:`_run_sleep_time_creation`.
    """

    payload_key: str
    block_type: str
    scope: Scope
    agent_id: str | None
    current_content: str
    expected_updated_at: datetime | None


async def _run_sleep_time_creation(
    *,
    conversation_id: str,
    user_id: str,
    substantive_count: int,
    outcome: Any,
    prompt: str,
    schema: dict,
    sections: list[_SleepSection],
) -> None:
    """Shared post-LLM pipeline for both 2-block and 4-block sleep-time paths.

    Calls the LLM, parses the JSON response, applies the empty-string
    sentinel per section (LLM signals "no change to this section" by
    returning it empty), enforces ``BLOCK_SIZE_LIMITS`` per ``block_type``,
    and writes the changed sections in one atomic CAS batch. Logs ``outcome``
    with a ``scope:user|agent|both`` tag so DD can split routing quality.
    """
    from framework.memory.memory_service import (
        MemoryUpdate,
        cas_update_memory_blocks_atomic,
    )
    from framework.services.service_registry import ServiceRegistry

    llm_service = ServiceRegistry.get("llm_service")
    response = await llm_service.create_chat_completion(
        messages=[{"role": "user", "content": prompt}],
        model=DEFAULT_TOOL_LLM_MODEL,
        temperature=0.0,
        stream=False,
        max_tokens=3000,
        response_format=schema,
        tenant_id=get_tenant_id(),
        model_use_case="tool",
    )

    raw_content = response.choices[0].message.content
    if not raw_content:
        outcome("skipped_empty_response")
        return
    # The LLM produced a non-empty response. Persist the creation count
    # now so malformed/oversized outputs don't trigger repeated retries
    # (the LLM will produce the same bad output). Only truly empty
    # responses (above) allow a retry.
    await _set_last_creation_count(conversation_id, substantive_count)
    try:
        payload = json.loads(raw_content)
    except json.JSONDecodeError as exc:
        outcome("skipped_malformed", level=logging.WARNING, error=repr(str(exc)))
        return
    if payload.get("unchanged"):
        outcome("unchanged")
        return

    resolved = [(sec, str(payload.get(sec.payload_key) or "").strip() or sec.current_content) for sec in sections]
    if all(new == sec.current_content for sec, new in resolved):
        outcome("unchanged")
        return

    if any(len(new) > BLOCK_SIZE_LIMITS[sec.block_type] for sec, new in resolved):
        outcome(
            "skipped_oversize",
            level=logging.WARNING,
            **{f"{sec.payload_key}_chars": len(new) for sec, new in resolved},
        )
        return

    updates: list[MemoryUpdate] = []
    scope_changed: dict[Scope, bool] = {"user": False, "agent": False}
    for sec, new in resolved:
        if new == sec.current_content:
            continue
        updates.append(
            MemoryUpdate(
                block_type=sec.block_type,
                content=new,
                expected_updated_at=sec.expected_updated_at,
                scope=sec.scope,
                agent_id=sec.agent_id,
            )
        )
        scope_changed[sec.scope] = True

    scope_tag = _scope_tag(scope_changed["user"], scope_changed["agent"])
    try:
        result = await cas_update_memory_blocks_atomic(user_id, updates)
        if result is None:
            outcome("skipped_cas_conflict", scope_tag=scope_tag)
            return
    except ValueError as e:
        outcome("skipped_invariant", level=logging.WARNING, error=repr(str(e)))
        return

    outcome(
        "updated",
        scope_tag=scope_tag,
        **{f"{sec.payload_key}_delta": f"{len(sec.current_content)}->{len(new)}" for sec, new in resolved},
    )


def _section_from_block(
    *,
    payload_key: str,
    block_type: str,
    scope: Scope,
    agent_id: str | None,
    block: Any,
) -> _SleepSection:
    """Build a section spec from a (possibly missing) memory block."""
    return _SleepSection(
        payload_key=payload_key,
        block_type=block_type,
        scope=scope,
        agent_id=agent_id,
        current_content=block.content if block else "",
        expected_updated_at=block.updated_at if block else None,
    )


async def _run_wiki_curation(
    *,
    conversation_id: str,
    user_id: str,
    conversation_text: str,
    outcome: Any,
) -> None:
    from framework.wiki.sleep_time_curator import run_sleep_time_wiki_curation

    await run_sleep_time_wiki_curation(
        conversation_id=conversation_id,
        user_id=user_id,
        conversation_text=conversation_text,
        outcome=outcome,
    )


async def _create_user_only(
    *,
    conversation_id: str,
    user_id: str,
    conversation_text: str,
    substantive_count: int,
    outcome: Any,
) -> None:
    """User-scope-only sleep-time path (no agent_id captured)."""
    from framework.memory.memory_service import get_memory_block

    core_block, archival_block = await asyncio.gather(
        get_memory_block(user_id, "core"),
        get_memory_block(user_id, "archival"),
    )
    sections = [
        _section_from_block(payload_key="core", block_type="core", scope="user", agent_id=None, block=core_block),
        _section_from_block(
            payload_key="archival", block_type="archival", scope="user", agent_id=None, block=archival_block
        ),
    ]
    prompt = _CREATION_PROMPT.format(
        current_core=sections[0].current_content or "(empty)",
        current_archival=sections[1].current_content or "(empty)",
        conversation=conversation_text,
    )
    await _run_sleep_time_creation(
        conversation_id=conversation_id,
        user_id=user_id,
        substantive_count=substantive_count,
        outcome=outcome,
        prompt=prompt,
        schema=_MEMORY_UPDATE_SCHEMA,
        sections=sections,
    )


async def _create_with_agent_scope(
    *,
    conversation_id: str,
    user_id: str,
    agent_id: str,
    db: Any,
    conversation_text: str,
    substantive_count: int,
    outcome: Any,
) -> None:
    """4-block sleep-time path: routes facts across user + agent scopes."""
    from framework.memory.memory_service import get_memory_block

    # Block fetches are independent — gather in parallel to halve the
    # pre-LLM latency vs. four sequential round-trips.
    agent_label, user_core_block, user_archival_block, agent_core_block, agent_archival_block = await asyncio.gather(
        _resolve_agent_label(db, agent_id),
        get_memory_block(user_id, "core"),
        get_memory_block(user_id, "archival"),
        get_memory_block(user_id, "core", scope="agent", agent_id=agent_id),
        get_memory_block(user_id, "archival", scope="agent", agent_id=agent_id),
    )

    sections = [
        _section_from_block(
            payload_key="user_core", block_type="core", scope="user", agent_id=None, block=user_core_block
        ),
        _section_from_block(
            payload_key="user_archival",
            block_type="archival",
            scope="user",
            agent_id=None,
            block=user_archival_block,
        ),
        _section_from_block(
            payload_key="agent_core",
            block_type="core",
            scope="agent",
            agent_id=agent_id,
            block=agent_core_block,
        ),
        _section_from_block(
            payload_key="agent_archival",
            block_type="archival",
            scope="agent",
            agent_id=agent_id,
            block=agent_archival_block,
        ),
    ]
    prompt = _CREATION_PROMPT_WITH_AGENT.format(
        agent_label=agent_label,
        current_user_core=sections[0].current_content or "(empty)",
        current_user_archival=sections[1].current_content or "(empty)",
        current_agent_core=sections[2].current_content or "(empty)",
        current_agent_archival=sections[3].current_content or "(empty)",
        conversation=conversation_text,
    )
    await _run_sleep_time_creation(
        conversation_id=conversation_id,
        user_id=user_id,
        substantive_count=substantive_count,
        outcome=outcome,
        prompt=prompt,
        schema=_MEMORY_UPDATE_SCHEMA_WITH_AGENT,
        sections=sections,
    )


def _format_parts(parts: list[Any]) -> str:
    lines: list[str] = []
    for part in parts:
        if (
            part.part_type in _FILTERED_PART_TYPES
            or getattr(part, "status", None) in _FILTERED_PART_STATUSES
            or not part.content
        ):
            continue
        display_type = "agent" if part.part_type == AGENT_TEXT_PART_TYPE else part.part_type
        started_at = getattr(part, "started_at", None) or getattr(part, "created_at", None)
        if isinstance(started_at, datetime):
            started_at = started_at.isoformat()
        label = f"{display_type} [{started_at}]" if isinstance(started_at, str) and started_at else display_type
        lines.append(f"{label}: {part.content[:500]}")
    return "\n".join(lines[-20:])
