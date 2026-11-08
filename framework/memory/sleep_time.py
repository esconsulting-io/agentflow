"""Sleep-time memory creation — reviews conversations after they settle and updates memory."""

import asyncio
from collections import OrderedDict
from collections.abc import Callable
import contextlib
from datetime import datetime
import json
import logging
from typing import Any

import redis.exceptions

from config import settings
from config.settings import DEFAULT_TOOL_LLM_MODEL
from framework.citations.egress import expand_citation_arguments, expand_visible_citation_parts
from framework.context.tool_context import get_tenant_id
from framework.database.base import (
    AGENT_REASONING_PART_TYPE,
    AGENT_TEXT_PART_TYPE,
    SYSTEM_EVENT_PART_TYPES,
    TRACE_PHASE_PART_TYPES,
    MemoryData,
    ShorthandMemoryError,
)
from framework.execution.runtime_scope_snapshot import RuntimeScopeSnapshot, capture_current_runtime_scope_snapshot
from framework.llm.litellm_service import ModelPricingMissingError
from framework.llm.model_registry import background_reasoning_for_model
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger
from framework.memory.embedding import validate_memory_embedding_pricing
from framework.memory.maintenance_progress import (
    MaintenanceClaim,
    abandon_maintenance_safely,
    claim_maintenance,
    current_maintenance_claim,
    finish_maintenance,
    has_claimable_maintenance,
    maintenance_usage_context,
    prepare_maintenance,
    record_maintenance_application,
)
from framework.memory.memory_service import MAX_MEMORY_OPERATIONS, MemoryOperation, MemoryScopePartition, Scope
from framework.observability.metrics import safe_increment
from framework.observability.usage_context import agent_usage_attribution, main_agent_usage_attribution
from framework.utils.async_tasks import fire_and_forget
from framework.utils.datetime_utils import iso_or_none

logger = get_logger()

_FILTERED_PART_TYPES = frozenset(
    {
        "tool_request",
        "tool_response",
        "sub_agent_request",
        "sub_agent_response",
        *SYSTEM_EVENT_PART_TYPES,
        *TRACE_PHASE_PART_TYPES,
        AGENT_REASONING_PART_TYPE,
    }
)
_FILTERED_PART_STATUSES = frozenset({"streaming", "failed_partial", "cancelled_partial"})

_MAX_TRACKED_CONVERSATIONS = 5000
_CAPTURE_CURRENT_RUNTIME_SCOPE = object()

# Monotonic counter per conversation to debounce rapid scheduling (LRU-bounded).
_schedule_counter: OrderedDict[str, int] = OrderedDict()
# Conversations where the agent explicitly wrote Core/Archival memory via the save_memory tool.
_suppressed_conversations: OrderedDict[str, bool] = OrderedDict()

# A deterministic pricing failure requires operator repair and process restart.
# Tenant IDs only: never cache credentials, conversation contents or user IDs.
_pricing_blocked_tenants: set[str] = set()


def sleep_time_enabled(tenant_id: str) -> bool:
    """Shared admission check for event, recovery and queued maintenance work."""
    return settings.AGENTFLOW_SLEEP_TIME_ENABLED and tenant_id not in _pricing_blocked_tenants


def _block_missing_pricing(tenant_id: str, error: ModelPricingMissingError) -> None:
    if tenant_id not in _pricing_blocked_tenants:
        _pricing_blocked_tenants.add(tenant_id)
        logger.error(
            "Sleep-time maintenance blocked: repair model pricing and restart this process to resume",
            event="sleep_time.pricing_blocked",
            data={"tenant": tenant_id, "model": error.model_name},
        )


_REDIS_GEN_KEY_PREFIX = "agentflow_sleep_gen:"
_REDIS_GEN_TTL_SEC = 300
_REDIS_SUPPRESSION_PREFIX = "agentflow_sleep_suppressed:"
_REDIS_SUPPRESSION_TTL_SEC = 3600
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
# supersession check, and sequence checkpoint still keep this from firing
# repeatedly on the same transcript slice.
MIN_NEW_PARTS = 2

# Per-scope cap on archival rows shown to the consolidation LLM. Core rows are
# bounded by the write-time core budget and shown in full to this maintainer;
# archival rows are not, so we surface only the N nearest (by embedding) to the
# conversation under review. This bounds prompt size and preserves LLM precision
# regardless of how large archival memory grows.
# The LLM can only update/delete rows it sees — far-away stale-row cleanup is a
# separate concern, and exact-duplicate dedup backstops the add-a-duplicate risk.
ARCHIVAL_CANDIDATE_LIMIT = 40

# The sleep-time LLM sees a token-budgeted transcript rather than arbitrary
# per-message character prefixes. This is intentionally shared by memory and
# Wiki curation so both background maintainers reason over the same decisions.
# This is a maximum review window, not a trigger threshold: shorter completed
# conversations are still collected by the scheduler below.
SLEEP_TIME_TRANSCRIPT_TOKEN_BUDGET = 100_000
_TRANSCRIPT_OMISSION_MARKER = "\n...[middle omitted to fit sleep-time token budget]...\n"
# Bound one background read so a very long conversation cannot monopolize the
# worker. A completed review schedules the next slice when more rows remain.
SLEEP_TIME_PART_FETCH_LIMIT = 1_000
# The default text-embedding-3-small provider accepts 8,191 input tokens. Keep
# the retrieval query below that hard provider limit; this is separate from the
# larger transcript window reviewed by the sleep-time LLM.
ARCHIVAL_QUERY_TOKEN_BUDGET = 8_000

_CONTRADICTION_POLICY = """\
CONTRADICTIONS AND CHANGES:
- Treat an explicit current-user statement as newer evidence than a stored memory.
- An explicit user request to forget a memory takes precedence: DELETE that row,
  even for a cancelled or rescheduled event. Do not ADD a replacement for it.
- If it clearly corrects or replaces a stored fact, UPDATE the matching row by its
  memory_number. Do not DELETE then ADD a replacement, or ADD another row for the same fact.
- Prefer UPDATE over DELETE when the replacement fact is known. DELETE only when
  the old fact is no longer true and no replacement is known.
- When the user reports an actual cancellation, the replacement fact is its
  cancelled status. UPDATE the same row, preserving event identity, dates and
  expiry unless the user changes them.
  A rescheduled event is also the same fact: UPDATE its dates, never DELETE then ADD.
- An event's expiry is an instant, not its calendar date. Use the stated end time
  and timezone; never expire an event before it starts. If rescheduling makes the
  old expiry too early and no new end time is known, explicitly clear expiry
  (set_valid_until=true, valid_until=null) rather than inventing a time or timezone.
- Do not change a memory because of assistant speculation, an unaccepted suggestion,
  quoted content, a hypothetical change, or an ambiguous implication. If the
  conflict is uncertain, make no operation.
- Keep both facts only when they can each be true, such as different time periods;
  preserve dates and use valid_until for time-bounded archival facts. Never store
  both sides of an unresolved contradiction as core.
"""

_SHORTHAND_POLICY = """\
INTERNAL SHORTHAND:
- Save shorthand only when the user states or confirms its meaning. Never save a
  meaning the assistant guessed, inferred, or proposed without user confirmation.
- Store it as CORE, one row per term, in exactly this form:
  `Shorthand: <term>[, <alias>...] = <canonical meaning> (<brief context>)`
- Put every alternate name the user gave for the same thing in that one row. A new
  alias or a corrected meaning UPDATEs the existing row; never ADD a second row for
  the term.
- The canonical name and a few words of context are enough. Do not copy record
  details (emails, phone numbers, amounts, IDs) into the row; other facts about
  the person or project stay ARCHIVAL.
"""

_CREATION_PROMPT = """\
You are maintaining a persistent memory profile for a user of an AI assistant.
This memory carries across all conversations. Review the conversation below and
return only row-level memory operations.

Current memories:
<memories>
{current_memories}
</memories>

Recent conversation:
<conversation>
{conversation}
</conversation>

Return JSON with one field: `operations`. Return at most {max_operations} operations.

Each operation has eight fields:
- action: "add", "update", or "delete"
- memory_number: temporary number from the current memory listing for update/delete; null for add
- scope: "user"
- agent_id: null
- kind: "core" or "archival" for add; "core", "archival", or null for update; null for delete
- content: full memory content for add; full replacement content or null to preserve for update; null for delete
- valid_until: ISO 8601 timestamp with timezone for expiring ARCHIVAL facts, otherwise null; null for delete
- set_valid_until: false for add/delete; on update, false preserves expiry and true changes or clears it

CORE memories contain durable facts eligible for automatic context within a
shared prompt budget. They may be omitted when that budget is full, so keep
them sparse and make every row matter on most turns:
- Communication preferences (format, tone, style)
- Identity (role, team, company, manager, timezone)
- Corrections the user has made (terminology, tools, processes)
- Internal shorthand: acronyms, nicknames or short names for people, project
  codenames, and internal jargon (see INTERNAL SHORTHAND)
- Behavioral patterns the user explicitly states or repeatedly demonstrates

ARCHIVAL memories contain specific facts useful when relevant:
- Active projects, deals, accounts, deadlines
- Specific decisions and their rationale
- People mentioned and their relationships
- Time-bound context (current quarter focus, upcoming events)

Update rules:
- ADD facts only when they are stated by the user, are explicit corrections, are
  accepted decisions, or are tool-grounded facts the user relied on.
- DO NOT save assistant speculation, draft content, rejected suggestions,
  secrets, credentials, or one-off operational chatter.
- Do not save information that AgentFlow already captures elsewhere; it does not need a duplicate memory.
- UPDATE an existing memory when the new fact refines, corrects, or combines it.
- REMOVE stale or time-bound facts that are clearly no longer relevant.
- REMOVE trivial details that won't matter in future conversations.
- Aim for the smallest set that captures everything durable and useful.
- PRESERVE DATES on time-bound facts (deadlines, decisions, events). Use explicit
  user dates and the transcript's timestamps to resolve relative dates; keep the
  relevant date in memory so future turns can still reason about "when".
- Set valid_until only when the fact has a clear end date. Use null for durable facts.
- On update, use set_valid_until=false and valid_until=null to preserve expiry.
- To change expiry, use set_valid_until=true with a timestamp; true with null explicitly clears it.
- UPDATE and DELETE may target only listed memory numbers, preserving their scope and agent_id.
- Memory numbers are temporary handles for this review, not persistent identifiers.

{contradiction_policy}
{shorthand_policy}
If nothing should change, return an empty operations array."""


def _build_memory_operation_schema(
    current_memories: list[MemoryData], *, active_agent_id: str | None
) -> dict[str, Any]:
    """Constrain destructive operations to the reviewed rows and their scopes."""
    alternatives: list[dict[str, Any]] = []
    scopes: list[tuple[Scope, str | None]] = [("user", None)]
    if active_agent_id is not None:
        scopes.append(("agent", active_agent_id))
    for scope, agent_id in scopes:
        has_candidates = any((memory.scope, memory.agent_id) == (scope, agent_id) for memory in current_memories)
        for action in ("add", "update", "delete"):
            if action != "add" and not has_candidates:
                continue
            for set_valid_until in (False, True) if action == "update" else (False,):
                properties = {
                    "action": {"type": "string", "const": action},
                    "memory_number": (
                        {"type": "null"}
                        if action == "add"
                        else {"type": "integer", "minimum": 1, "maximum": len(current_memories)}
                    ),
                    "scope": {"type": "string", "const": scope},
                    "agent_id": {"type": "null"} if agent_id is None else {"type": "string", "const": agent_id},
                    "kind": {"type": ["string", "null"], "enum": ["core", "archival", None]},
                    "content": {"type": ["string", "null"]},
                    "valid_until": {"type": ["string", "null"], "format": "date-time"},
                    "set_valid_until": {"type": "boolean", "const": set_valid_until},
                }
                if action == "add":
                    properties["kind"] = {"type": "string", "enum": ["core", "archival"]}
                    properties["content"] = {"type": "string"}
                elif action == "update" and not set_valid_until:
                    properties["valid_until"] = {"type": "null"}
                elif action == "delete":
                    for field in ("kind", "content", "valid_until"):
                        properties[field] = {"type": "null"}
                alternatives.append(strict_json_schema("memory_operation", properties)["json_schema"]["schema"])
    return strict_json_schema(
        "memory_operations",
        properties={
            "operations": {
                "type": "array",
                "items": {"anyOf": alternatives},
                "maxItems": MAX_MEMORY_OPERATIONS,
            }
        },
    )


_CREATION_PROMPT_WITH_AGENT = """\
You are maintaining a persistent memory profile for a user of an AI assistant.
The user is currently interacting with the {agent_label} agent. Memory is split
into TWO scopes:

USER scope (shared across every agent serving this user):
- USER CORE memories: durable facts eligible for automatic context across agents,
  subject to the shared prompt budget.
- USER ARCHIVAL memories: specific facts every agent should be able to recall on demand.

AGENT scope (only loaded when {agent_label} is active):
- AGENT CORE memories: durable facts eligible for automatic context when
  {agent_label} is running, subject to the shared prompt budget.
- AGENT ARCHIVAL memories: specific facts that only matter when {agent_label} is running.

Review the conversation below and return only row-level memory operations.

Current memories:
<memories>
{current_memories}
</memories>

Recent conversation:
<conversation>
{conversation}
</conversation>

Return JSON with one field: `operations`. Return at most {max_operations} operations.

Each operation has eight fields:
- action: "add", "update", or "delete"
- memory_number: temporary number from the current memory listing for update/delete; null for add
- scope: "user" or "agent"
- agent_id: null for user scope, "{agent_id}" for agent scope
- kind: "core" or "archival" for add; "core", "archival", or null for update; null for delete
- content: full memory content for add; full replacement content or null to preserve for update; null for delete
- valid_until: ISO 8601 timestamp with timezone for expiring ARCHIVAL facts, otherwise null; null for delete
- set_valid_until: false for add/delete; on update, false preserves expiry and true changes or clears it

ROUTING — USER vs AGENT scope:
- A fact belongs in USER scope if it would matter to a different agent. \
Examples: communication preferences, identity, role, company, timezone, \
internal shorthand, cross-cutting projects, durable corrections.
- A fact belongs in AGENT scope if it is specific to {agent_label}'s domain \
and would be noise (or wrong) for a different agent. Examples: a recurring \
template the user wants {agent_label} to use, an inbox/calendar/CRM \
convention that only applies inside {agent_label}.
- When unsure, prefer USER scope. AGENT scope is a tighter filter; \
over-using it loses the fact in cross-agent contexts.

CORE vs ARCHIVAL (applies to both scopes):
- CORE contains durable facts eligible for automatic context within a shared \
prompt budget: \
preferences (format, tone, style), identity (role, team, company, manager, \
timezone), corrections, internal shorthand (acronyms, nicknames or short names \
for people, project codenames, internal jargon; see INTERNAL SHORTHAND), and \
behavioral patterns the user explicitly states or repeatedly demonstrates. \
Keep each core set concise; every row should matter on most turns.
- ARCHIVAL contains specific facts useful when relevant: active projects, \
deals, accounts, deadlines, decisions and rationale, people mentioned and \
their relationships, time-bound context. Use one fact per memory row.

Update rules:
- ADD facts only when they are stated by the user, are explicit corrections, are \
  accepted decisions, or are tool-grounded facts the user relied on.
- DO NOT save assistant speculation, draft content, rejected suggestions, \
  secrets, credentials, or one-off operational chatter.
- Do not save information that AgentFlow already captures elsewhere; it does not need a duplicate memory.
- UPDATE an existing memory when the new fact refines, corrects, or combines it.
- REMOVE stale or time-bound facts that are clearly no longer relevant.
- REMOVE trivial details that won't matter in future conversations.
- To move a memory between core and archival, update its kind.
- Aim for the smallest set that captures everything durable and useful.
- PRESERVE DATES on time-bound facts (deadlines, decisions, events). Use explicit
  user dates and the transcript's timestamps to resolve relative dates; keep the
  relevant date in memory so future turns can still reason about "when".
- DEDUP across scopes: never store the same fact in both USER and AGENT scope. Pick the right scope.
- Set valid_until only when the fact has a clear end date. Use null for durable facts.
- On update, use set_valid_until=false and valid_until=null to preserve expiry.
- To change expiry, use set_valid_until=true with a timestamp; true with null explicitly clears it.
- UPDATE and DELETE may target only listed memory numbers, preserving their scope and agent_id.
- Memory numbers are temporary handles for this review, not persistent identifiers.

{contradiction_policy}
{shorthand_policy}
If nothing should change, return an empty operations array."""


def suppress_memory_creation(conversation_id: str) -> None:
    """Skip the next sleep-time memory creation for this conversation."""
    _lru_touch(_suppressed_conversations, conversation_id, True)

    async def _set_remote_suppression() -> None:
        redis = await _get_redis()
        if redis is None:
            return
        await redis.set(f"{_REDIS_SUPPRESSION_PREFIX}{conversation_id}", "1", ex=_REDIS_SUPPRESSION_TTL_SEC)

    coro = _set_remote_suppression()
    try:
        fire_and_forget(coro, description="sleep-time memory suppression")
    except RuntimeError:
        coro.close()


async def _consume_memory_suppression(conversation_id: str) -> bool:
    local_suppressed = conversation_id in _suppressed_conversations
    if local_suppressed:
        _suppressed_conversations.pop(conversation_id, None)

    redis = await _get_redis()
    if redis is None:
        return local_suppressed
    try:
        remote = await redis.getdel(f"{_REDIS_SUPPRESSION_PREFIX}{conversation_id}")
    except AttributeError:
        key = f"{_REDIS_SUPPRESSION_PREFIX}{conversation_id}"
        remote = await redis.get(key)
        if remote is not None:
            try:
                await redis.delete(key)
            except _REDIS_TRANSIENT_ERRORS as e:
                logger.warning(
                    f"sleep_time suppression Redis delete failed; remote suppression may replay: {e}",
                    event="memory.sleep_time.suppression_delete_failed",
                    data={"conversation_id": conversation_id, "error": str(e)},
                )
                safe_increment("memory.sleep_time.suppression_delete_failed")
    except _REDIS_TRANSIENT_ERRORS as e:
        logger.debug(f"sleep_time suppression read via Redis failed, using local fallback: {e}")
        remote = None
    return local_suppressed or remote is not None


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


async def _memory_enabled(user_id: str) -> bool:
    from framework.services.settings_service import SettingsService

    settings = await SettingsService().get_settings(user_id)
    return settings["capabilities"]["memoryEnabled"]


def schedule_memory_creation(
    conversation_id: str,
    user_id: str,
    tenant_id: str,
    agent_id: str | None = None,
    *,
    runtime_scope_snapshot: RuntimeScopeSnapshot | None | object = _CAPTURE_CURRENT_RUNTIME_SCOPE,
) -> None:
    if not sleep_time_enabled(tenant_id):
        return
    fresh_authenticated_activity = runtime_scope_snapshot is _CAPTURE_CURRENT_RUNTIME_SCOPE
    if fresh_authenticated_activity:
        from framework.context.tool_context import get_auth_principal

        principal = get_auth_principal()
        fresh_authenticated_activity = (
            principal is not None
            and principal.identity.kind == "human"
            and principal.delegated_actor is None
            and principal.token_use != "internal_proxy"
            and principal.tenant_name == tenant_id
            and principal.user_id == user_id
        )
        runtime_scope_snapshot = capture_current_runtime_scope_snapshot()
    if runtime_scope_snapshot is not None and not isinstance(runtime_scope_snapshot, RuntimeScopeSnapshot):
        raise TypeError("runtime_scope_snapshot must be a RuntimeScopeSnapshot or None")
    # Increment the local counter synchronously so rapid back-to-back calls
    # always see an updated value before the background task starts.
    local_gen = _schedule_counter.get(conversation_id, 0) + 1
    _lru_touch(_schedule_counter, conversation_id, local_gen)

    def _record_outcome(
        metric_name: str,
        name: str,
        level: int = logging.INFO,
        scope_tag: str | None = None,
        **fields: Any,
    ) -> None:
        extra = " ".join(f"{k}={v}" for k, v in fields.items())
        msg = f"{metric_name} outcome={name} conversation={conversation_id} user={user_id} {extra}".rstrip()
        logger.log(level, msg)
        # Operators alert on failure outcomes (skipped_malformed,
        # skipped_oversize, skipped_invariant, error). Only tag with
        # tenant when it's set — a literal "tenant:None" string is noisy
        # data in the metric pipeline.
        tags = [f"outcome:{name}"]
        if tenant_id:
            tags.append(f"tenant:{tenant_id}")
        if scope_tag:
            tags.append(scope_tag)
        safe_increment(metric_name, tags=tags)

    def _memory_outcome(name: str, level: int = logging.INFO, scope_tag: str | None = None, **fields: Any) -> None:
        _record_outcome("sleep_time_memory", name, level, scope_tag, **fields)

    def _wiki_outcome(name: str, level: int = logging.INFO, scope_tag: str | None = None, **fields: Any) -> None:
        _record_outcome("sleep_time_wiki_curation", name, level, scope_tag, **fields)

    async def _create():
        my_generation = await _sync_generation_to_redis(conversation_id, local_gen)
        await asyncio.sleep(CREATION_DELAY_SECONDS)

        if not sleep_time_enabled(tenant_id):
            return

        if await _read_generation(conversation_id) != my_generation:
            _memory_outcome("skipped_superseded")
            _wiki_outcome("wiki_skipped_superseded")
            return

        from framework.context.tool_context import build_internal_proxy_principal, set_full_context
        from framework.database.connection import get_database, set_current_tenant

        set_full_context(
            bearer_token=None,
            tenant_id=tenant_id,
            user_id=user_id,
            auth_principal=build_internal_proxy_principal(
                tenant_id=tenant_id,
                user_id=user_id,
                runtime_scope_snapshot=runtime_scope_snapshot,
            ),
        )
        set_current_tenant(tenant_id)
        try:
            db = await get_database()
        except Exception as error:  # noqa: BLE001 — report shared preparation failure
            _memory_outcome("error", level=logging.WARNING, error=repr(str(error)))
            _wiki_outcome("wiki_error", level=logging.WARNING, error=repr(str(error)))
            return
        made_progress = False
        has_more = False
        for operation in ("memory", "wiki"):
            if not sleep_time_enabled(tenant_id):
                return
            claim = await claim_maintenance(
                conversation_id,
                user_id,
                operation,
                allow_fresh_owner_activity=fresh_authenticated_activity,
            )
            if claim is None:
                continue
            claim_context = current_maintenance_claim.set(claim)
            observed_outcome = None
            provider_dispatch_started = False
            emit = _memory_outcome if operation == "memory" else _wiki_outcome

            def record(name, *, emit=emit, **fields):
                nonlocal observed_outcome
                observed_outcome = name
                emit(name, **fields)

            def mark_provider_dispatch_started(*, operation: str = operation) -> None:
                nonlocal provider_dispatch_started
                if not provider_dispatch_started:
                    tags = [f"operation:{operation}"]
                    if tenant_id:
                        tags.append(f"tenant:{tenant_id}")
                    safe_increment("sleep_time_provider_dispatch", tags=tags)
                provider_dispatch_started = True

            try:
                parts = await db.get_conversation_parts(
                    conversation_id,
                    parent_call_id=None,
                    limit=SLEEP_TIME_PART_FETCH_LIMIT,
                    min_seq=claim.after_seq if claim.after_seq >= 0 else None,
                )
                # Parts appended after the claim belong to the next run.
                parts = [part for part in parts if part.seq <= claim.through_seq]
                if not parts:
                    await finish_maintenance(claim, completed_seq=None, outcome="no_parts")
                    continue
                review_parts, processed_seq = _select_review_parts(parts)
                has_more |= len(parts) == SLEEP_TIME_PART_FETCH_LIMIT or processed_seq != parts[-1].seq
                substantive_count = sum(_format_part_line(part) is not None for part in review_parts)
                canonical_review_parts = await expand_visible_citation_parts(review_parts, surface="sleep_time")
                conversation_text = _format_parts(canonical_review_parts)
                if substantive_count < MIN_NEW_PARTS:
                    # Only content-free rows can be retired without a review.
                    cursor = processed_seq if substantive_count == 0 else None
                    if cursor is not None:
                        claim = await prepare_maintenance(claim, reviewed_parts=review_parts)
                        if not await record_maintenance_application(claim, outcome="insufficient_content"):
                            emit("needs_reconciliation", level=logging.WARNING)
                            continue
                    await finish_maintenance(claim, completed_seq=cursor, outcome="insufficient_content")
                    made_progress |= cursor is not None
                    continue
                if not sleep_time_enabled(tenant_id):
                    await finish_maintenance(claim, completed_seq=None, outcome="paused")
                    return
                await validate_memory_embedding_pricing(tenant_id)
                if not sleep_time_enabled(tenant_id):
                    await finish_maintenance(claim, completed_seq=None, outcome="paused")
                    return
                claim = await prepare_maintenance(claim, reviewed_parts=review_parts)
                if operation == "memory":
                    attribution = (
                        agent_usage_attribution(agent_id=agent_id) if agent_id else main_agent_usage_attribution()
                    )
                    # Cover archival-query and memory-write embeddings as well as
                    # the review chat call; all are part of the same off-turn job.
                    with attribution:
                        if not await _memory_enabled(user_id):
                            record("skipped_disabled")
                        elif await _consume_memory_suppression(conversation_id):
                            record("skipped_suppressed")
                        elif agent_id:
                            await _create_with_agent_scope(
                                conversation_id=conversation_id,
                                user_id=user_id,
                                agent_id=agent_id,
                                db=db,
                                conversation_text=conversation_text,
                                processed_seq=processed_seq,
                                outcome=record,
                                on_provider_dispatch=mark_provider_dispatch_started,
                                maintenance_claim=claim,
                                partition=MemoryScopePartition(claim.scope_partition_key),
                            )
                        else:
                            await _create_user_only(
                                conversation_id=conversation_id,
                                user_id=user_id,
                                conversation_text=conversation_text,
                                processed_seq=processed_seq,
                                outcome=record,
                                on_provider_dispatch=mark_provider_dispatch_started,
                                maintenance_claim=claim,
                                partition=MemoryScopePartition(claim.scope_partition_key),
                            )
                else:
                    await _run_wiki_curation(
                        conversation_id=conversation_id,
                        user_id=user_id,
                        conversation_text=conversation_text,
                        # The claim owns this value; background work must not
                        # reconstruct scope from ambient request context.
                        scope_partition_key=claim.scope_partition_key,
                        outcome=record,
                        on_provider_dispatch=mark_provider_dispatch_started,
                        maintenance_claim=claim,
                    )
                if observed_outcome in {
                    "updated",
                    "unchanged",
                    "skipped_suppressed",
                    "wiki_updated",
                    "wiki_unchanged",
                    "wiki_skipped_low_confidence",
                    "wiki_skipped_exists",
                    "wiki_skipped_missing",
                }:
                    # Actual writes retain this proof in the same transaction as
                    # the Memory/Wiki effect. Validated no-ops have no effect
                    # transaction, so record their proof here before completion.
                    if observed_outcome not in {
                        "updated",
                        "wiki_updated",
                    } and not await record_maintenance_application(claim, outcome=observed_outcome):
                        emit("needs_reconciliation", level=logging.WARNING)
                        continue
                    completed = await finish_maintenance(
                        claim,
                        completed_seq=processed_seq,
                        outcome=observed_outcome,
                    )
                    made_progress |= completed
                    if not completed:
                        emit("needs_reconciliation", level=logging.WARNING)
                elif observed_outcome == "skipped_disabled":
                    if provider_dispatch_started:
                        emit("needs_reconciliation", level=logging.WARNING)
                    else:
                        await abandon_maintenance_safely(claim, outcome=observed_outcome)
                else:
                    # A failed/partial provider or application outcome is not
                    # completion. Retain its claim for explicit reconciliation.
                    emit("needs_reconciliation", level=logging.WARNING)
            except ModelPricingMissingError as error:
                _block_missing_pricing(tenant_id, error)
                if not provider_dispatch_started:
                    await abandon_maintenance_safely(claim, outcome="pricing_missing")
                # The runtime can raise this after starting the memory stage;
                # preserve the claim because earlier effects may have committed.
                return
            except asyncio.CancelledError:
                if not provider_dispatch_started:
                    await abandon_maintenance_safely(claim, outcome="cancelled_before_dispatch")
                raise
            except Exception as error:  # noqa: BLE001 — independent operation progress must survive failure
                if not provider_dispatch_started:
                    await abandon_maintenance_safely(claim, outcome="preparation_error")
                emit("error" if operation == "memory" else "wiki_error", level=logging.WARNING, error=repr(str(error)))
            finally:
                current_maintenance_claim.reset(claim_context)

        if made_progress:
            should_continue = has_more
            if not should_continue:
                try:
                    should_continue = await has_claimable_maintenance(conversation_id, user_id)
                except Exception as error:  # noqa: BLE001 — preserve the wake-up when its durable check is unavailable
                    _memory_outcome("continuation_check_error", level=logging.WARNING, error=repr(str(error)))
                    should_continue = True
            if should_continue:
                schedule_memory_creation(
                    conversation_id,
                    user_id,
                    tenant_id,
                    agent_id,
                    runtime_scope_snapshot=runtime_scope_snapshot,
                )

    fire_and_forget(_create(), description="sleep-time memory creation")


async def _run_sleep_time_creation(
    *,
    conversation_id: str,
    user_id: str,
    processed_seq: int | None,
    outcome: Any,
    prompt: str,
    current_memories: list[MemoryData],
    active_agent_id: str | None,
    on_provider_dispatch: Callable[[], None] | None = None,
    maintenance_claim: MaintenanceClaim | None = None,
    partition: MemoryScopePartition,
) -> None:
    """Call the LLM and apply row-level memory operations."""
    from framework.memory.memory_service import apply_memory_operations
    from framework.services.service_registry import ServiceRegistry

    llm_service = ServiceRegistry.get("llm_service")
    # The agent-scope path passes a real ``active_agent_id``; the user-scope path
    # passes ``None`` because ``_create`` has already cleared the agent
    # contextvars, so ``LLMUsageContext(agent_id=None)`` would record the row as
    # "Unattributed". User-scope memory creation is MainAgent's work, so bind it
    # to the MainAgent bar; the agent-scope path keeps its id-based attribution.
    attribution = main_agent_usage_attribution() if active_agent_id is None else contextlib.nullcontext()
    dispatch_reported = False

    def report_provider_dispatch() -> None:
        nonlocal dispatch_reported
        if dispatch_reported:
            return
        dispatch_reported = True
        if on_provider_dispatch is not None:
            on_provider_dispatch()

    with attribution:
        response = await llm_service.create_chat_completion(
            messages=[{"role": "user", "content": prompt}],
            model=DEFAULT_TOOL_LLM_MODEL,
            temperature=0.0,
            stream=False,
            # Pin background reasoning explicitly: this helper must never inherit a
            # chat-path reasoning default, whose change would silently move its
            # cost and latency budget.
            reasoning=background_reasoning_for_model(DEFAULT_TOOL_LLM_MODEL),
            max_tokens=3000,
            response_format=_build_memory_operation_schema(current_memories, active_agent_id=active_agent_id),
            tenant_id=get_tenant_id(),
            context=maintenance_usage_context(agent_id=active_agent_id),
            _on_provider_dispatch=report_provider_dispatch,
        )
        report_provider_dispatch()

    raw_content = response.choices[0].message.content
    if not raw_content:
        outcome("skipped_empty_response")
        return
    if processed_seq is None:
        raise RuntimeError("sleep-time review has no processed conversation sequence")
    try:
        payload = json.loads(raw_content)
    except json.JSONDecodeError as exc:
        outcome("skipped_malformed", level=logging.WARNING, error=repr(str(exc)))
        return

    try:
        payload = expand_citation_arguments(payload, None)
        operations = _parse_memory_operations(
            payload, current_memories=current_memories, active_agent_id=active_agent_id
        )
    except ValueError as e:
        outcome("skipped_malformed", level=logging.WARNING, error=repr(str(e)))
        return
    if not operations:
        outcome("unchanged")
        return

    scope_changed: dict[Scope, bool] = {"user": False, "agent": False}
    for operation in operations:
        scope_changed[operation.scope] = True
    scope_tag = _scope_tag(scope_changed["user"], scope_changed["agent"])
    try:
        if not await _memory_enabled(user_id):
            outcome("skipped_disabled")
            return
        # A shorthand-contract rejection names one operation; drop only that operation (logged) and
        # apply the rest, so one duplicate shorthand add cannot discard unrelated valid memory updates.
        rejected_operations = 0
        while True:
            try:
                operation_results = await apply_memory_operations(
                    user_id,
                    operations,
                    source_conversation_id=conversation_id,
                    maintenance_claim=maintenance_claim,
                    partition=partition,
                )
                break
            except ShorthandMemoryError as e:
                if e.operation_index is None:
                    raise
                rejected = operations.pop(e.operation_index)
                rejected_operations += 1
                logger.warning(
                    f"Sleep-time dropped a memory operation that broke the shorthand contract: {e}",
                    event="sleep_time.shorthand_operation_rejected",
                    data={"conversation": conversation_id, "action": rejected.action, "memory_id": rejected.id},
                )
                if not operations:
                    outcome("skipped_invariant", level=logging.WARNING, scope_tag=scope_tag, error=repr(str(e)))
                    return
    except ValueError as e:
        outcome_name = "skipped_oversize" if "exceeds maximum size" in str(e) else "skipped_invariant"
        outcome(outcome_name, level=logging.WARNING, scope_tag=scope_tag, error=repr(str(e)))
        return
    outcome(
        "updated",
        scope_tag=scope_tag,
        operations=len(operations),
        rows=len(operation_results),
        rejected=rejected_operations,
    )


def _format_current_memories(memories: list[MemoryData]) -> str:
    if not memories:
        return "(none)"
    lines: list[str] = []
    for memory_number, memory in enumerate(memories, start=1):
        agent_value = json.dumps(memory.agent_id) if memory.agent_id is not None else "null"
        lines.append(
            "- "
            f"memory_number={memory_number}; "
            f"scope={memory.scope}; "
            f"agent_id={agent_value}; "
            f"kind={memory.kind}; "
            f"valid_until={json.dumps(iso_or_none(memory.valid_until, assume_utc=True))}; "
            f"content={json.dumps(memory.content)}"
        )
    return "\n".join(lines)


def _parse_memory_operations(
    payload: dict[str, Any], *, current_memories: list[MemoryData], active_agent_id: str | None
) -> list[MemoryOperation]:
    if not isinstance(payload, dict) or set(payload) != {"operations"}:
        raise ValueError("memory response must contain only operations")
    raw_operations = payload["operations"]
    if not isinstance(raw_operations, list):
        raise ValueError("operations must be a list")
    if len(raw_operations) > MAX_MEMORY_OPERATIONS:
        raise ValueError(f"operations cannot exceed {MAX_MEMORY_OPERATIONS} items")

    operations: list[MemoryOperation] = []
    required_fields = {
        "action",
        "memory_number",
        "scope",
        "agent_id",
        "kind",
        "content",
        "valid_until",
        "set_valid_until",
    }
    for index, raw_operation in enumerate(raw_operations):
        if not isinstance(raw_operation, dict):
            raise ValueError(f"operation {index} must be an object")
        for field in sorted(required_fields):
            if field not in raw_operation:
                raise ValueError(f"operation {index} {field} is required")
        if set(raw_operation) != required_fields:
            raise ValueError(f"operation {index} contains unexpected fields")
        set_valid_until = raw_operation["set_valid_until"]
        memory_number = raw_operation["memory_number"]
        reviewed_memory = None
        if raw_operation["action"] == "add":
            if memory_number is not None:
                raise ValueError(f"operation {index} add memory_number must be null")
        else:
            if type(memory_number) is not int or not 1 <= memory_number <= len(current_memories):
                raise ValueError(f"operation {index} memory_number must identify a reviewed memory")
            reviewed_memory = current_memories[memory_number - 1]
        scope = raw_operation["scope"]
        agent_id = raw_operation["agent_id"]
        raw_valid_until = raw_operation["valid_until"]
        valid_until: datetime | None = None
        if raw_valid_until is not None:
            if not isinstance(raw_valid_until, str):
                raise ValueError(f"operation {index} valid_until must be an ISO 8601 string or null")
            try:
                valid_until = datetime.fromisoformat(raw_valid_until)
            except ValueError as exc:
                raise ValueError(f"operation {index} valid_until must be ISO 8601") from exc
            if valid_until.tzinfo is None or valid_until.utcoffset() is None:
                raise ValueError(f"operation {index} valid_until must include a timezone")
        if scope == "agent":
            if active_agent_id is None:
                raise ValueError(f"operation {index} cannot use agent scope without an active agent")
            if agent_id != active_agent_id:
                raise ValueError(f"operation {index} agent_id must match the active agent")

        try:
            operation = MemoryOperation(
                action=raw_operation["action"],
                id=reviewed_memory.id if reviewed_memory is not None else None,
                content=raw_operation["content"],
                kind=raw_operation["kind"],
                scope=scope,
                agent_id=agent_id,
                valid_until=valid_until,
                set_valid_until=set_valid_until,
            )
        except ValueError as exc:
            raise ValueError(f"operation {index} {exc}") from exc
        if reviewed_memory is not None and (operation.scope, operation.agent_id) != (
            reviewed_memory.scope,
            reviewed_memory.agent_id,
        ):
            raise ValueError(f"operation {index} scope and agent_id must match the reviewed memory")
        operations.append(operation)
    return operations


async def _run_wiki_curation(
    *,
    conversation_id: str,
    user_id: str,
    conversation_text: str,
    scope_partition_key: str | None,
    outcome: Any,
    on_provider_dispatch: Callable[[], None] | None = None,
    maintenance_claim: MaintenanceClaim | None = None,
) -> None:
    from framework.wiki.sleep_time_curator import run_sleep_time_wiki_curation

    await run_sleep_time_wiki_curation(
        conversation_id=conversation_id,
        user_id=user_id,
        conversation_text=conversation_text,
        scope_partition_key=scope_partition_key,
        outcome=outcome,
        on_provider_dispatch=on_provider_dispatch,
        maintenance_claim=maintenance_claim,
    )


async def _select_archival_candidates(
    user_id: str,
    conversation_text: str,
    *,
    agent_id: str | None,
    on_provider_dispatch: Callable[[], None] | None = None,
    partition: MemoryScopePartition | None = None,
) -> tuple[list[MemoryData], list[MemoryData]]:
    """Embed the conversation slice once and pick its nearest archival rows per scope.

    Returns ``(user_candidates, agent_candidates)``; the agent list is empty when
    no agent is active. A non-substantive (empty) slice yields no candidates —
    nothing to consolidate against, so the LLM sees core rows only. Embedding
    failures propagate so the cycle fails loudly rather than consolidating blind.
    """
    from framework.memory.embedding import embed_memory_query, resolve_memory_embedding_model
    from framework.memory.memory_service import select_archival_candidates

    slice_text = conversation_text.strip()
    if not slice_text:
        return [], []

    embedding_query = _truncate_transcript_line(slice_text, ARCHIVAL_QUERY_TOKEN_BUDGET)
    if not embedding_query:
        return [], []
    dispatch_reported = False

    def report_provider_dispatch() -> None:
        nonlocal dispatch_reported
        if dispatch_reported:
            return
        dispatch_reported = True
        if on_provider_dispatch is not None:
            on_provider_dispatch()

    embedding_model = await resolve_memory_embedding_model()
    embedding = await embed_memory_query(
        embedding_query, model=embedding_model, on_provider_dispatch=report_provider_dispatch
    )
    user_candidates = await select_archival_candidates(
        user_id,
        embedding,
        query_embedding_model=embedding_model,
        scope="user",
        limit=ARCHIVAL_CANDIDATE_LIMIT,
        partition=partition,
    )
    if agent_id is None:
        return user_candidates, []
    agent_candidates = await select_archival_candidates(
        user_id,
        embedding,
        query_embedding_model=embedding_model,
        scope="agent",
        agent_id=agent_id,
        limit=ARCHIVAL_CANDIDATE_LIMIT,
        partition=partition,
    )
    return user_candidates, agent_candidates


async def _create_user_only(
    *,
    conversation_id: str,
    user_id: str,
    conversation_text: str,
    processed_seq: int | None,
    outcome: Any,
    on_provider_dispatch: Callable[[], None] | None = None,
    maintenance_claim: MaintenanceClaim | None = None,
    partition: MemoryScopePartition,
) -> None:
    """User-scope-only sleep-time path (no agent_id captured)."""
    from framework.memory.memory_service import list_core_memories

    core_memories = await list_core_memories(user_id, scope="user", partition=partition)
    archival_candidates, _ = await _select_archival_candidates(
        user_id,
        conversation_text,
        agent_id=None,
        on_provider_dispatch=on_provider_dispatch,
        partition=partition,
    )
    current_memories = [*core_memories, *archival_candidates]
    prompt = _CREATION_PROMPT.format(
        current_memories=_format_current_memories(current_memories),
        conversation=conversation_text,
        max_operations=MAX_MEMORY_OPERATIONS,
        contradiction_policy=_CONTRADICTION_POLICY,
        shorthand_policy=_SHORTHAND_POLICY,
    )
    await _run_sleep_time_creation(
        conversation_id=conversation_id,
        user_id=user_id,
        processed_seq=processed_seq,
        outcome=outcome,
        prompt=prompt,
        current_memories=current_memories,
        active_agent_id=None,
        on_provider_dispatch=on_provider_dispatch,
        maintenance_claim=maintenance_claim,
        partition=partition,
    )


async def _create_with_agent_scope(
    *,
    conversation_id: str,
    user_id: str,
    agent_id: str,
    db: Any,
    conversation_text: str,
    processed_seq: int | None,
    outcome: Any,
    on_provider_dispatch: Callable[[], None] | None = None,
    maintenance_claim: MaintenanceClaim | None = None,
    partition: MemoryScopePartition,
) -> None:
    """Agent-aware sleep-time path: routes facts across user + agent scopes."""
    from framework.memory.memory_service import list_core_memories

    agent_label, user_core, agent_core = await asyncio.gather(
        _resolve_agent_label(db, agent_id),
        list_core_memories(user_id, scope="user", partition=partition),
        list_core_memories(user_id, scope="agent", agent_id=agent_id, partition=partition),
    )
    user_archival, agent_archival = await _select_archival_candidates(
        user_id,
        conversation_text,
        agent_id=agent_id,
        on_provider_dispatch=on_provider_dispatch,
        partition=partition,
    )

    current_memories = [*user_core, *user_archival, *agent_core, *agent_archival]
    prompt = _CREATION_PROMPT_WITH_AGENT.format(
        agent_label=agent_label,
        agent_id=agent_id,
        current_memories=_format_current_memories(current_memories),
        conversation=conversation_text,
        max_operations=MAX_MEMORY_OPERATIONS,
        contradiction_policy=_CONTRADICTION_POLICY,
        shorthand_policy=_SHORTHAND_POLICY,
    )
    await _run_sleep_time_creation(
        conversation_id=conversation_id,
        user_id=user_id,
        processed_seq=processed_seq,
        outcome=outcome,
        prompt=prompt,
        current_memories=current_memories,
        active_agent_id=agent_id,
        on_provider_dispatch=on_provider_dispatch,
        maintenance_claim=maintenance_claim,
        partition=partition,
    )


def _count_transcript_tokens(text: str) -> int:
    from framework.llm.litellm_service import _litellm_token_counter

    count = _litellm_token_counter(model=DEFAULT_TOOL_LLM_MODEL, text=text)
    if count <= 0:
        raise RuntimeError("sleep-time transcript token counting is unavailable")
    return count


def _truncate_transcript_line(text: str, token_budget: int) -> str:
    if _count_transcript_tokens(text) <= token_budget:
        return text
    if token_budget <= _count_transcript_tokens(_TRANSCRIPT_OMISSION_MARKER):
        return ""

    low = 0
    high = len(text)
    best = ""
    while low <= high:
        kept_chars = (low + high) // 2
        head_chars = (kept_chars + 1) // 2
        tail_chars = kept_chars // 2
        candidate = f"{text[:head_chars]}{_TRANSCRIPT_OMISSION_MARKER}{text[len(text) - tail_chars :]}"
        if _count_transcript_tokens(candidate) <= token_budget:
            best = candidate
            low = kept_chars + 1
        else:
            high = kept_chars - 1
    return best


def _format_part_line(part: Any) -> str | None:
    if (
        part.part_type in _FILTERED_PART_TYPES
        or getattr(part, "status", None) in _FILTERED_PART_STATUSES
        or not part.content
    ):
        return None
    display_type = "agent" if part.part_type == AGENT_TEXT_PART_TYPE else part.part_type
    started_at = getattr(part, "started_at", None) or getattr(part, "created_at", None)
    if isinstance(started_at, datetime):
        started_at = started_at.isoformat()
    label = f"{display_type} [{started_at}]" if isinstance(started_at, str) and started_at else display_type
    return f"{label}: {part.content}"


def _select_review_parts(parts: list[Any]) -> tuple[list[Any], int | None]:
    """Keep the oldest unprocessed prefix that fits one review window."""
    selected: list[Any] = []
    remaining_tokens = SLEEP_TIME_TRANSCRIPT_TOKEN_BUDGET
    newline_tokens = _count_transcript_tokens("\n")
    has_line = False
    for part in parts:
        if getattr(part, "status", None) == "streaming":
            break
        line = _format_part_line(part)
        if line is None:
            selected.append(part)
            continue
        separator_tokens = newline_tokens if has_line else 0
        available_tokens = remaining_tokens - separator_tokens
        if available_tokens <= 0:
            break
        line_tokens = _count_transcript_tokens(line)
        if line_tokens > available_tokens:
            if not has_line:
                # The formatter can preserve the head and tail of one
                # oversized line; include it so the watermark advances.
                selected.append(part)
            break
        selected.append(part)
        remaining_tokens = available_tokens - line_tokens
        has_line = True
    return selected, max((part.seq for part in selected), default=None)


def _format_parts(parts: list[Any]) -> str:
    lines = [line for part in parts if (line := _format_part_line(part)) is not None]

    selected: list[str] = []
    remaining_tokens = SLEEP_TIME_TRANSCRIPT_TOKEN_BUDGET
    for line in lines:
        separator_tokens = _count_transcript_tokens("\n") if selected else 0
        available_tokens = remaining_tokens - separator_tokens
        if available_tokens <= 0:
            break
        line_tokens = _count_transcript_tokens(line)
        if line_tokens <= available_tokens:
            selected.append(line)
            remaining_tokens = available_tokens - line_tokens
            continue
        truncated = _truncate_transcript_line(line, available_tokens)
        if truncated:
            selected.append(truncated)
        break
    transcript = "\n".join(selected)
    if not transcript:
        return ""
    return _truncate_transcript_line(transcript, SLEEP_TIME_TRANSCRIPT_TOKEN_BUDGET)
