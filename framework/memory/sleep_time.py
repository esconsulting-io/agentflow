"""Sleep-time memory creation — reviews conversations after they settle and updates memory."""

import asyncio
from collections import OrderedDict
import contextlib
import json
import logging
from typing import Any

from config.settings import DEFAULT_TOOL_LLM_MODEL
from framework.context.tool_context import get_tenant_id
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger
from framework.memory.memory_service import BLOCK_SIZE_LIMITS
from framework.observability.metrics import safe_increment
from framework.utils.async_tasks import fire_and_forget

logger = get_logger()

_FILTERED_PART_TYPES = frozenset(
    {
        "tool_request",
        "tool_response",
        "sub_agent_request",
        "sub_agent_response",
        "system_context",
    }
)

_MAX_TRACKED_CONVERSATIONS = 5000

# Monotonic counter per conversation to debounce rapid scheduling (LRU-bounded).
_schedule_counter: OrderedDict[str, int] = OrderedDict()
# Substantive part count at last creation, per conversation (LRU-bounded).
_last_creation_count: OrderedDict[str, int] = OrderedDict()
# Conversations where the agent explicitly wrote memory via the update_memory tool.
_suppressed_conversations: OrderedDict[str, bool] = OrderedDict()

_REDIS_GEN_KEY_PREFIX = "agentflow_sleep_gen:"
_REDIS_GEN_TTL_SEC = 300
_REDIS_LAST_COUNT_PREFIX = "agentflow_sleep_lastcount:"
_REDIS_LAST_COUNT_TTL_SEC = 3600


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
MIN_NEW_PARTS = 4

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
- Behavioral patterns (what frustrates them, what they value)
Keep core memory under 20 entries. Every entry should matter on most turns.

ARCHIVAL MEMORY contains specific facts useful when relevant:
- Active projects, deals, accounts, deadlines
- Specific decisions and their rationale
- People mentioned and their relationships
- Time-bound context (current quarter focus, upcoming events)
One fact per line, each starting with "- ". Typically 20-50 entries.

Update rules for BOTH sections:
- ADD new facts from the conversation worth remembering long-term.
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
        except Exception as e:  # noqa: BLE001 — Redis outage degrades to local fallback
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
        except Exception as e:  # noqa: BLE001 — Redis outage degrades to local fallback
            logger.debug(f"sleep_time generation read via Redis failed, using local fallback: {e}")
    return _schedule_counter.get(conversation_id, 0)


async def _get_last_creation_count(conversation_id: str) -> int:
    redis = await _get_redis()
    if redis is not None:
        try:
            val = await redis.get(f"{_REDIS_LAST_COUNT_PREFIX}{conversation_id}")
            if val is not None:
                return int(val)
        except Exception as e:  # noqa: BLE001 — Redis outage degrades to local fallback
            logger.debug(f"sleep_time last-count read via Redis failed, using local fallback: {e}")
    return _last_creation_count.get(conversation_id, 0)


async def _set_last_creation_count(conversation_id: str, count: int) -> None:
    _lru_touch(_last_creation_count, conversation_id, count)
    redis = await _get_redis()
    if redis is not None:
        with contextlib.suppress(Exception):
            await redis.set(
                f"{_REDIS_LAST_COUNT_PREFIX}{conversation_id}",
                str(count),
                ex=_REDIS_LAST_COUNT_TTL_SEC,
            )


def schedule_memory_creation(
    conversation_id: str,
    user_id: str,
    tenant_id: str,
) -> None:
    # Increment the local counter synchronously so rapid back-to-back calls
    # always see an updated value before the background task starts.
    local_gen = _schedule_counter.get(conversation_id, 0) + 1
    _lru_touch(_schedule_counter, conversation_id, local_gen)

    def _outcome(name: str, level: int = logging.INFO, **fields: Any) -> None:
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
        safe_increment("sleep_time_memory", tags=tags)

    async def _create():
        my_generation = await _sync_generation_to_redis(conversation_id, local_gen)
        await asyncio.sleep(CREATION_DELAY_SECONDS)

        if await _read_generation(conversation_id) != my_generation:
            _outcome("skipped_superseded")
            return

        if conversation_id in _suppressed_conversations:
            _suppressed_conversations.pop(conversation_id, None)
            _outcome("skipped_suppressed")
            return

        try:
            from framework.context.tool_context import set_full_context
            from framework.database.connection import get_database, set_current_tenant
            from framework.memory.memory_service import (
                MemoryUpdate,
                cas_update_memory_blocks_atomic,
                get_memory_block,
            )
            from framework.services.service_registry import ServiceRegistry

            set_full_context(bearer_token=None, tenant_id=tenant_id, user_id=user_id)
            set_current_tenant(tenant_id)

            db = await get_database()
            parts = await db.get_conversation_parts(conversation_id)
            if not parts:
                _outcome("skipped_no_parts")
                return

            substantive_count = sum(1 for p in parts if p.part_type not in _FILTERED_PART_TYPES and p.content)
            last_count = await _get_last_creation_count(conversation_id)
            if substantive_count - last_count < MIN_NEW_PARTS:
                _outcome("skipped_min_parts", new_parts=substantive_count - last_count)
                return

            conversation_text = _format_parts(parts)
            core_block = await get_memory_block(user_id, "core")
            archival_block = await get_memory_block(user_id, "archival")
            current_core = core_block.content if core_block else ""
            current_archival = archival_block.content if archival_block else ""
            # Capture pre-LLM updated_at for CAS so a concurrent user/agent
            # edit during the LLM call rejects this write.
            core_expected_at = core_block.updated_at if core_block else None
            archival_expected_at = archival_block.updated_at if archival_block else None

            llm_service = ServiceRegistry.get("llm_service")
            prompt = _CREATION_PROMPT.format(
                current_core=current_core or "(empty)",
                current_archival=current_archival or "(empty)",
                conversation=conversation_text,
            )
            response = await llm_service.create_chat_completion(
                messages=[{"role": "user", "content": prompt}],
                model=DEFAULT_TOOL_LLM_MODEL,
                temperature=0.0,
                stream=False,
                max_tokens=3000,
                response_format=_MEMORY_UPDATE_SCHEMA,
                tenant_id=get_tenant_id(),
            )

            raw_content = response.choices[0].message.content
            if not raw_content:
                _outcome("skipped_empty_response")
                return
            # The LLM produced a non-empty response. Persist the creation
            # count now so malformed/oversized outputs don't trigger
            # repeated retries (the LLM will produce the same bad output).
            # Only truly empty responses (above) allow a retry.
            await _set_last_creation_count(conversation_id, substantive_count)
            try:
                payload = json.loads(raw_content)
            except json.JSONDecodeError as exc:
                _outcome("skipped_malformed", level=logging.WARNING, error=repr(str(exc)))
                return
            if payload.get("unchanged"):
                _outcome("unchanged")
                return

            new_core = str(payload.get("core") or "").strip()
            new_archival = str(payload.get("archival") or "").strip()

            # Guard per-block: the LLM may signal "no change to this
            # block" by returning it empty while legitimately updating the
            # other. Preserve the existing block instead of wiping it.
            if not new_core:
                new_core = current_core
            if not new_archival:
                new_archival = current_archival
            if new_core == current_core and new_archival == current_archival:
                _outcome("unchanged")
                return

            core_limit = BLOCK_SIZE_LIMITS["core"]
            archival_limit = BLOCK_SIZE_LIMITS["archival"]
            if len(new_core) > core_limit or len(new_archival) > archival_limit:
                _outcome(
                    "skipped_oversize",
                    level=logging.WARNING,
                    core_chars=len(new_core),
                    archival_chars=len(new_archival),
                )
                return

            updates: list[MemoryUpdate] = []
            if new_core != current_core:
                updates.append(MemoryUpdate(block_type="core", content=new_core, expected_updated_at=core_expected_at))
            if new_archival != current_archival:
                updates.append(
                    MemoryUpdate(block_type="archival", content=new_archival, expected_updated_at=archival_expected_at)
                )
            try:
                result = await cas_update_memory_blocks_atomic(user_id, updates)
                if result is None:
                    _outcome("skipped_cas_conflict")
                    return
            except ValueError as e:
                _outcome("skipped_invariant", level=logging.WARNING, error=repr(str(e)))
                return

            _outcome(
                "updated",
                core_delta=f"{len(current_core)}->{len(new_core)}",
                archival_delta=f"{len(current_archival)}->{len(new_archival)}",
            )
        except (ValueError, TypeError, RuntimeError) as e:
            _outcome("error", level=logging.WARNING, error=repr(str(e)))

    fire_and_forget(_create(), description="sleep-time memory creation")


def _format_parts(parts: list[Any]) -> str:
    lines: list[str] = []
    for part in parts:
        if part.part_type in _FILTERED_PART_TYPES or not part.content:
            continue
        lines.append(f"{part.part_type}: {part.content[:500]}")
    return "\n".join(lines[-20:])
