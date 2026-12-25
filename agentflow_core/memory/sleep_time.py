"""Sleep-time memory creation — reviews conversations after they settle and updates memory."""

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
import json
import logging
from typing import Any

import redis.exceptions

from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.citations.egress import expand_citation_arguments, expand_visible_citation_parts
from agentflow_core.config.settings import settings
from agentflow_core.context.tool_context import (
    build_internal_proxy_principal,
    get_auth_principal,
    get_tenant_id,
    set_full_context,
)
from agentflow_core.database.base import (
    AGENT_REASONING_PART_TYPE,
    AGENT_TEXT_PART_TYPE,
    SYSTEM_EVENT_PART_TYPES,
    TRACE_PHASE_PART_TYPES,
    ConversationPartData,
    MemoryBudgetExceeded,
    MemoryData,
    ShorthandMemoryError,
)
from agentflow_core.database.connection import get_database, set_current_tenant
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot, capture_current_runtime_scope_snapshot
from agentflow_core.execution.scoped_runtime import merge_runtime_effective_settings
from agentflow_core.llm.billing.errors import ModelPricingMissingError
from agentflow_core.llm.reasoning import background_reasoning_for_model
from agentflow_core.llm.tenant_resolution import resolve_task_model
from agentflow_core.llm.usage_helpers import count_local_tokens
from agentflow_core.maintenance_progress import (
    MAX_MAINTENANCE_REVIEW_PARTS,
    REVIEW_OUTCOMES,
    MaintenanceClaim,
    MemoryReviewOutcome,
    Operation,
    OutcomeRecorder,
    PendingMaintenance,
    abandon_maintenance_safely,
    claim_maintenance,
    current_maintenance_claim,
    finish_maintenance,
    has_claimable_maintenance,
    maintenance_usage_context,
    prepare_maintenance,
    record_maintenance_application,
)
from agentflow_core.memory.embedding import (
    embed_memory_query,
    resolve_memory_embedding_model,
    validate_memory_embedding_pricing,
)
from agentflow_core.memory.memory_service import (
    MAX_MEMORY_OPERATIONS,
    MemoryOperation,
    Scope,
    apply_memory_operations,
    list_core_memories,
    select_archival_candidates,
    validate_memory_expiry,
)
from agentflow_core.memory.prompt_memory import MemoryScopePartition
from agentflow_core.model_requests.response_formats import strict_json_schema
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_increment
from agentflow_core.observability.usage_context import agent_usage_attribution, main_agent_usage_attribution
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.settings.reader import SettingsReader
from agentflow_core.utils.async_tasks import fire_and_forget
from agentflow_core.utils.datetime_utils import iso_or_none
from agentflow_core.utils.redis_pool import get_shared_redis
from agentflow_core.utils.service_registry import ServiceRegistry
from agentflow_core.wiki.sleep_time_curator import run_sleep_time_wiki_curation

logger = get_logger()

MEMORY_REVIEW_MAX_TOKENS = 3000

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

# Monotonic counter per conversation to debounce rapid scheduling (LRU-bounded).
_schedule_counter: OrderedDict[str, int] = OrderedDict()


class _SleepTimeLocalState:
    """Process-local review gates; ``reset`` restores a fresh process."""

    __slots__ = ("pricing_blocked_tenants", "suppressed_conversations")

    def __init__(self) -> None:
        # Forget requests suppress one review so the reviewer cannot immediately restore the removed memory.
        self.suppressed_conversations: OrderedDict[str, bool] = OrderedDict()
        # A deterministic pricing failure requires operator repair and process restart.
        # Tenant IDs only: never cache credentials, conversation contents or user IDs.
        self.pricing_blocked_tenants: set[str] = set()

    def reset(self) -> None:
        self.suppressed_conversations.clear()
        self.pricing_blocked_tenants.clear()


_local = _SleepTimeLocalState()


def sleep_time_enabled(tenant_id: str) -> bool:
    """Shared admission check for event, recovery and queued maintenance work."""
    return settings.AGENTFLOW_SLEEP_TIME_ENABLED and tenant_id not in _local.pricing_blocked_tenants


def _block_missing_pricing(tenant_id: str, error: ModelPricingMissingError) -> None:
    if tenant_id not in _local.pricing_blocked_tenants:
        _local.pricing_blocked_tenants.add(tenant_id)
        logger.error(
            "Sleep-time maintenance blocked: repair model pricing and restart this process to resume",
            event="sleep_time.pricing_blocked",
            data={"tenant": tenant_id, "model": error.model_name},
        )


# Cross-worker coordination state (debounce generation, suppression flags) lives in Redis. When Redis is not
# configured or a Redis call fails, each process falls back to its own in-memory state: debounce generations and
# suppression flags are then per-process, so another worker can run a review this process debounced or suppressed.
# Every Redis failure emits a ``sleep_time.redis_unavailable`` warning naming the operation.
_REDIS_GEN_KEY_PREFIX = "agentflow:sleep:generation:"
_REDIS_GEN_TTL_SEC = 300
_REDIS_SUPPRESSION_PREFIX = "agentflow:sleep:suppression:"
_REDIS_SUPPRESSION_TTL_SEC = 3600
_REDIS_TRANSIENT_ERRORS = (redis.exceptions.RedisError, OSError)


def _log_redis_unavailable(operation: str, conversation_id: str, error: Exception) -> None:
    logger.warning(
        f"Sleep-time Redis {operation} failed; using process-local state",
        event="sleep_time.redis_unavailable",
        data={"operation": operation, "conversation_id": conversation_id, "error": str(error)},
    )


async def _get_redis() -> Any | None:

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
# bounded by each scope's write-time core budget and shown in full to this maintainer;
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
# The default text-embedding-3-small provider accepts 8,191 input tokens. Keep
# the retrieval query below that hard provider limit; this is separate from the
# larger transcript window reviewed by the sleep-time LLM.
ARCHIVAL_QUERY_TOKEN_BUDGET = 8_000

_CONTRADICTION_POLICY = """\
CONTRADICTIONS AND CHANGES:
- Compare transcript statement timestamps with each stored row's updated_at (UTC).
  A conflicting statement older than the stored row must not UPDATE or DELETE it,
  or ADD a contradictory replacement: this may be a delayed review of an old slice.
  A newer explicit user correction can replace the stored fact. When chronology
  is uncertain, leave the conflicting memory unchanged.
- An explicit user request to forget a memory takes precedence only when it is
  current or newer than the stored row's updated_at: DELETE that row, even for a
  cancelled or rescheduled event. Do not ADD a replacement for it. An older forget
  request must not delete a memory the user subsequently saved again.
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


_REVIEW_INTRO = "You are maintaining a persistent memory profile for a user of an AI assistant.\n"

_USER_SCOPE_INTRO = """\
This memory carries across all conversations, and every memory is in USER scope.
"""

_AGENT_SCOPE_INTRO = """\
The user is currently interacting with the {agent_label} agent. Memory is split
into TWO scopes:

USER scope (shared across every agent serving this user):
- USER CORE memories: durable facts eligible for automatic context across agents.
- USER ARCHIVAL memories: specific facts every agent should be able to recall on demand.

AGENT scope (only loaded when {agent_label} is active):
- AGENT CORE memories: durable facts eligible for automatic context when
  {agent_label} is running.
- AGENT ARCHIVAL memories: specific facts that only matter when {agent_label} is running.
"""

_REVIEW_INPUT = """\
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
- scope: {scope_values}
- agent_id: {agent_id_values}
- kind: "core" or "archival" for add; "core", "archival", or null for update; null for delete
- content: full memory content for add; full replacement content or null to preserve for update; null for delete
- valid_until: ISO 8601 timestamp with timezone for expiring ARCHIVAL facts, otherwise null; null for delete
- set_valid_until: false for add/delete; on update, false preserves expiry and true changes or clears it
"""

_AGENT_ROUTING_POLICY = """\
ROUTING — USER vs AGENT scope:
- A fact belongs in USER scope if it would matter to a different agent.
  Examples: communication preferences, identity, role, company, timezone,
  internal shorthand, cross-cutting projects, durable corrections.
- A fact belongs in AGENT scope if it is specific to {agent_label}'s domain
  and would be noise (or wrong) for a different agent. Examples: a recurring
  template the user wants {agent_label} to use, an inbox/calendar/CRM
  convention that only applies inside {agent_label}.
- When unsure, prefer USER scope. AGENT scope is a tighter filter;
  over-using it loses the fact in cross-agent contexts.
"""

_KIND_POLICY = """\
CORE memories contain durable facts eligible for automatic context. Each scope
has its own core prompt budget, and core rows may be omitted when that budget is
full, so keep them sparse and make every row matter on most turns:
- Communication preferences (format, tone, style)
- Identity (role, team, company, manager, timezone)
- Corrections the user has made (terminology, tools, processes)
- Internal shorthand: acronyms, nicknames or short names for people, project
  codenames, and internal jargon (see INTERNAL SHORTHAND)
- Behavioral patterns the user explicitly states or repeatedly demonstrates

ARCHIVAL memories contain specific facts useful on their own in a later conversation, one fact per row:
- The user's role in a project, their commitments, deadlines, or decisions they rely on
- People and relationships relevant to the user
- Time-bound context (current quarter focus, upcoming events)
Keep the fact that changes how the agent should help. A project overview, a decision history,
or a reusable procedure belongs on a Wiki page. Avoid splitting such a document into memory rows.
"""

_UPDATE_RULES = """\
Update rules:
- ADD facts only when they are stated by the user, are explicit corrections, are
  accepted decisions, or are tool-grounded facts the user relied on.
- DO NOT save assistant speculation, draft content, rejected suggestions,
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
- Set valid_until only when the fact has a clear end date. Use null for durable facts.
- On update, use set_valid_until=false and valid_until=null to preserve expiry.
- To change expiry, use set_valid_until=true with a timestamp; true with null explicitly clears it.
- UPDATE and DELETE may target only listed memory numbers, preserving their scope and agent_id.
- Memory numbers are temporary handles for this review, not persistent identifiers.
"""

_AGENT_DEDUP_RULE = (
    "- DEDUP across scopes: never store the same fact in both USER and AGENT scope. Pick the right scope.\n"
)


@dataclass(frozen=True, slots=True)
class _ReviewAgent:
    """The active agent whose scope a memory review may write, with the name the prompt shows for it."""

    agent_id: str
    label: str


def _build_memory_review_prompt(
    *, current_memories: list[MemoryData], conversation_text: str, agent: _ReviewAgent | None
) -> str:
    """Assemble the memory review prompt for a user-only review or one that routes across user and agent scope."""
    review_input = _REVIEW_INPUT.format(
        current_memories=_format_current_memories(current_memories),
        conversation=conversation_text,
        max_operations=MAX_MEMORY_OPERATIONS,
        scope_values='"user"' if agent is None else '"user" or "agent"',
        agent_id_values="null" if agent is None else f'null for user scope, "{agent.agent_id}" for agent scope',
    )
    if agent is None:
        sections = [_REVIEW_INTRO + _USER_SCOPE_INTRO, review_input, _KIND_POLICY, _UPDATE_RULES]
    else:
        sections = [
            _REVIEW_INTRO + _AGENT_SCOPE_INTRO.format(agent_label=agent.label),
            review_input,
            _AGENT_ROUTING_POLICY.format(agent_label=agent.label),
            _KIND_POLICY,
            _UPDATE_RULES + _AGENT_DEDUP_RULE,
        ]
    return "\n".join(
        [
            *sections,
            _CONTRADICTION_POLICY,
            _SHORTHAND_POLICY,
            "If nothing should change, return an empty operations array.",
        ]
    )


def _maintenance_key(tenant_id: str, conversation_id: str) -> str:
    """Conversation IDs are unique only within their tenant database."""
    return json.dumps([tenant_id, conversation_id], separators=(",", ":"))


async def suppress_memory_creation(tenant_id: str, conversation_id: str) -> None:
    """Protect an explicit forget from being immediately reversed by the next review."""
    key = _maintenance_key(tenant_id, conversation_id)
    redis = await _get_redis()
    if redis is None:
        _lru_touch(_local.suppressed_conversations, key, True)
        return
    _local.suppressed_conversations.pop(key, None)
    try:
        await redis.set(f"{_REDIS_SUPPRESSION_PREFIX}{key}", "1", ex=_REDIS_SUPPRESSION_TTL_SEC)
    except _REDIS_TRANSIENT_ERRORS as e:
        # An uncertain SET may already have succeeded. A second local token
        # could suppress a later review after another worker consumes Redis.
        logger.warning(
            "Memory suppression could not be confirmed in Redis",
            event="sleep_time.suppression_write_unconfirmed",
            data={"conversation_id": conversation_id, "error": str(e)},
        )


async def consume_memory_suppression(tenant_id: str, conversation_id: str) -> bool:
    key = _maintenance_key(tenant_id, conversation_id)
    local_suppressed = key in _local.suppressed_conversations
    if local_suppressed:
        _local.suppressed_conversations.pop(key, None)

    redis = await _get_redis()
    if redis is None:
        return local_suppressed
    try:
        remote = await redis.getdel(f"{_REDIS_SUPPRESSION_PREFIX}{key}")
    except _REDIS_TRANSIENT_ERRORS as e:
        _log_redis_unavailable("suppression_read", conversation_id, e)
        return local_suppressed
    return remote is not None


async def _sync_generation_to_redis(run: "_MaintenanceRun", local_gen: int) -> int:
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
            key = f"{_REDIS_GEN_KEY_PREFIX}{run.coordination_key}"
            async with redis.pipeline(transaction=True) as pipeline:
                pipeline.incr(key).expire(key, _REDIS_GEN_TTL_SEC)
                gen, _ = await pipeline.execute()
            _lru_touch(_schedule_counter, run.coordination_key, gen)
            return gen
        except _REDIS_TRANSIENT_ERRORS as e:
            _log_redis_unavailable("generation_bump", run.conversation_id, e)
    return local_gen


async def _read_generation(run: "_MaintenanceRun") -> int:
    """Read the current generation counter without incrementing."""
    redis = await _get_redis()
    if redis is not None:
        try:
            val = await redis.get(f"{_REDIS_GEN_KEY_PREFIX}{run.coordination_key}")
            if val is not None:
                return int(val)
        except _REDIS_TRANSIENT_ERRORS as e:
            _log_redis_unavailable("generation_read", run.conversation_id, e)
    return _schedule_counter.get(run.coordination_key, 0)


async def _resolve_agent_label(db: Any, agent_id: str) -> str:
    """Return the agent's name for the review prompt, or its id when no agent row matches."""
    agent = await AgentDefinitionStore(db).get_agent(agent_id)
    return agent.name if agent is not None else agent_id


def _scope_tag(updated_user: bool, updated_agent: bool) -> str | None:
    """Return the metric tag suffix for which scopes carried writes."""
    if updated_user and updated_agent:
        return "scope:both"
    if updated_user:
        return "scope:user"
    if updated_agent:
        return "scope:agent"
    return None


async def _memory_learning_enabled(user_id: str) -> bool:
    user_settings = merge_runtime_effective_settings(await SettingsReader().get_settings(user_id), get_auth_principal())
    return user_settings["capabilities"]["memoryLearningEnabled"]


@dataclass(frozen=True, slots=True)
class _MaintenanceRun:
    """One scheduled maintenance pass over a conversation: whose it is and the runtime scope it runs under."""

    conversation_id: str
    user_id: str
    tenant_id: str
    agent_id: str | None
    runtime_scope_snapshot: RuntimeScopeSnapshot | None
    # A fresh, direct request from the conversation owner may re-enroll legacy progress and refresh its scope.
    fresh_owner_activity: bool

    @property
    def coordination_key(self) -> str:
        return _maintenance_key(self.tenant_id, self.conversation_id)


# Metric names per operation; loop-level outcomes carry the operation's prefix inside the wiki metric.
_OUTCOME_METRICS: dict[Operation, str] = {"memory": "sleep_time_memory", "wiki": "sleep_time_wiki_curation"}
_ERROR_OUTCOMES: dict[Operation, str] = {"memory": "error", "wiki": "wiki_error"}
_SUPERSEDED_OUTCOMES: dict[Operation, str] = {"memory": "skipped_superseded", "wiki": "wiki_skipped_superseded"}


def _record_outcome(
    run: _MaintenanceRun,
    operation: Operation,
    name: str,
    *,
    level: int = logging.INFO,
    scope_tag: str | None = None,
    exc_info: bool = False,
    **fields: Any,
) -> None:
    """Log and count one named maintenance outcome; operators alert on the error and reconciliation outcomes."""
    metric_name = _OUTCOME_METRICS[operation]
    logger.log(
        level,
        f"Sleep-time {operation} maintenance for conversation {run.conversation_id}: {name}",
        exc_info=exc_info,
        event=f"{metric_name}.{name}",
        data={
            "outcome": name,
            "conversation_id": run.conversation_id,
            "user_id": run.user_id,
            "tenant_id": run.tenant_id,
            **fields,
        },
    )
    tags = [f"outcome:{name}", f"tenant:{run.tenant_id}"]
    if scope_tag is not None:
        tags.append(scope_tag)
    safe_increment(metric_name, tags=tags)


class _OperationAttempt:
    """One claimed operation's reported review outcome and whether it reached a paid provider."""

    def __init__(self, run: _MaintenanceRun, operation: Operation) -> None:
        self._run = run
        self.operation: Operation = operation
        self.outcome: str | None = None
        self.provider_dispatched = False

    def record(self, name: str, /, *, level: int = logging.INFO, scope_tag: str | None = None, **fields: Any) -> None:
        """Record the review's outcome, which decides how its claim settles."""
        self.outcome = name
        self.report(name, level=level, scope_tag=scope_tag, **fields)

    def report(
        self,
        name: str,
        /,
        *,
        level: int = logging.INFO,
        scope_tag: str | None = None,
        exc_info: bool = False,
        **fields: Any,
    ) -> None:
        """Log and count an outcome of the surrounding claim handling without changing the review's outcome."""
        _record_outcome(self._run, self.operation, name, level=level, scope_tag=scope_tag, exc_info=exc_info, **fields)

    def mark_provider_dispatched(self) -> None:
        """Note that a paid provider call started; idempotent, and counted once per claimed operation."""
        if not self.provider_dispatched:
            safe_increment(
                "sleep_time_provider_dispatch",
                tags=[f"operation:{self.operation}", f"tenant:{self._run.tenant_id}"],
            )
        self.provider_dispatched = True


@dataclass(frozen=True, slots=True)
class _OperationResult:
    advanced: bool = False
    has_more: bool = False
    # Maintenance was paused or blocked for the tenant: no further operation or continuation runs.
    halt_run: bool = False


async def _review_memory_slice(
    run: _MaintenanceRun, db: Any, claim: MaintenanceClaim, conversation_text: str, attempt: _OperationAttempt
) -> None:
    """Memory maintenance for one claimed slice, attributed to the active agent or to MainAgent."""
    attribution = agent_usage_attribution(agent_id=run.agent_id) if run.agent_id else main_agent_usage_attribution()
    # Cover archival-query and memory-write embeddings as well as the review chat call.
    with attribution:
        if not await _memory_learning_enabled(run.user_id):
            attempt.record("skipped_disabled")
        elif await consume_memory_suppression(run.tenant_id, run.conversation_id):
            attempt.record("skipped_suppressed")
        else:
            await review_memory(
                conversation_id=run.conversation_id,
                user_id=run.user_id,
                agent_id=run.agent_id,
                db=db,
                conversation_text=conversation_text,
                outcome=attempt.record,
                on_provider_dispatch=attempt.mark_provider_dispatched,
                maintenance_claim=claim,
                partition=MemoryScopePartition(claim.scope_partition_key),
            )


async def _curate_wiki_slice(
    run: _MaintenanceRun, _db: Any, claim: MaintenanceClaim, conversation_text: str, attempt: _OperationAttempt
) -> None:
    """Wiki maintenance for one claimed slice."""
    await run_sleep_time_wiki_curation(
        conversation_id=run.conversation_id,
        user_id=run.user_id,
        conversation_text=conversation_text,
        # The claim owns this value; background work must not reconstruct scope from ambient request context.
        scope_partition_key=claim.scope_partition_key,
        outcome=attempt.record,
        on_provider_dispatch=attempt.mark_provider_dispatched,
        maintenance_claim=claim,
    )


_ReviewSlice = Callable[[_MaintenanceRun, Any, MaintenanceClaim, str, _OperationAttempt], Awaitable[None]]

# Memory runs before wiki; each operation holds its own claim and cursor.
_MAINTENANCE_OPERATIONS: tuple[tuple[Operation, _ReviewSlice], ...] = (
    ("memory", _review_memory_slice),
    ("wiki", _curate_wiki_slice),
)


async def _settle_review(claim: MaintenanceClaim, attempt: _OperationAttempt, processed_seq: int | None) -> bool:
    """Settle a reviewed claim by its outcome's disposition; return whether the cursor advanced."""
    outcome = attempt.outcome
    disposition = "unresolved" if outcome is None else REVIEW_OUTCOMES[claim.operation][outcome]
    if outcome is None or disposition == "unresolved":
        attempt.report("needs_reconciliation", level=logging.WARNING)
        return False
    if disposition == "disabled":
        if attempt.provider_dispatched:
            attempt.report("needs_reconciliation", level=logging.WARNING)
        else:
            await abandon_maintenance_safely(claim, outcome=outcome)
        return False
    if disposition == "rejected":
        if not await finish_maintenance(claim, completed_seq=None, outcome=outcome):
            attempt.report("needs_reconciliation", level=logging.WARNING)
        return False
    if disposition == "no_op" and not await record_maintenance_application(claim, outcome=outcome):
        attempt.report("needs_reconciliation", level=logging.WARNING)
        return False
    completed = await finish_maintenance(claim, completed_seq=processed_seq, outcome=outcome)
    if not completed:
        attempt.report("needs_reconciliation", level=logging.WARNING)
    return completed


@dataclass(frozen=True, slots=True)
class _PreparedReviewSlice:
    parts: list[ConversationPartData]
    processed_seq: int | None
    has_more: bool
    substantive_count: int
    text: str


async def _run_maintenance_operation(
    run: _MaintenanceRun,
    db: Any,
    operation: Operation,
    review: _ReviewSlice,
    *,
    prepared_slices: dict[tuple[str, str | None, int, int], _PreparedReviewSlice],
) -> _OperationResult:
    """Claim one operation, review its next slice and settle the claim by the outcome."""
    claim = await claim_maintenance(
        run.conversation_id,
        run.user_id,
        operation,
        allow_fresh_owner_activity=run.fresh_owner_activity,
    )
    if claim is None:
        return _OperationResult()
    attempt = _OperationAttempt(run, operation)
    has_more = False
    claim_context = current_maintenance_claim.set(claim)
    try:
        # A run has one conversation and principal snapshot. Reuse only identical owner/partition/cursor bounds;
        # each curator still prepares and settles its own independent durable claim.
        slice_key = (claim.user_id, claim.scope_partition_key, claim.after_seq, claim.through_seq)
        prepared = prepared_slices.get(slice_key)
        if prepared is None:
            parts = await ConversationPartReadStore(db).get_conversation_parts(
                run.conversation_id,
                parent_call_id=None,
                limit=MAX_MAINTENANCE_REVIEW_PARTS,
                min_seq=claim.after_seq if claim.after_seq >= 0 else None,
            )
            # Parts appended after the claim belong to the next run.
            parts = [part for part in parts if part.seq <= claim.through_seq]
            if not parts:
                await finish_maintenance(claim, completed_seq=None, outcome="no_parts")
                return _OperationResult()
            review_parts, processed_seq = _select_review_parts(parts)
            has_more = len(parts) == MAX_MAINTENANCE_REVIEW_PARTS or processed_seq != parts[-1].seq
            substantive_count = sum(_format_part_line(part) is not None for part in review_parts)
            canonical_review_parts = await expand_visible_citation_parts(review_parts, surface="sleep_time")
            conversation_text = _format_parts(canonical_review_parts)
            prepared = _PreparedReviewSlice(review_parts, processed_seq, has_more, substantive_count, conversation_text)
            prepared_slices[slice_key] = prepared
        review_parts, processed_seq = prepared.parts, prepared.processed_seq
        has_more, substantive_count, conversation_text = prepared.has_more, prepared.substantive_count, prepared.text
        if substantive_count < MIN_NEW_PARTS:
            # Only content-free rows can be retired without a review.
            cursor = processed_seq if substantive_count == 0 else None
            if cursor is not None:
                claim = await prepare_maintenance(claim, reviewed_parts=review_parts)
                if not await record_maintenance_application(claim, outcome="insufficient_content"):
                    attempt.report("needs_reconciliation", level=logging.WARNING)
                    return _OperationResult(has_more=has_more)
            await finish_maintenance(claim, completed_seq=cursor, outcome="insufficient_content")
            return _OperationResult(advanced=cursor is not None, has_more=has_more)
        if not sleep_time_enabled(run.tenant_id):
            await finish_maintenance(claim, completed_seq=None, outcome="paused")
            return _OperationResult(halt_run=True)
        await validate_memory_embedding_pricing(run.tenant_id)
        if not sleep_time_enabled(run.tenant_id):
            await finish_maintenance(claim, completed_seq=None, outcome="paused")
            return _OperationResult(halt_run=True)
        claim = await prepare_maintenance(claim, reviewed_parts=review_parts)
        await review(run, db, claim, conversation_text, attempt)
        return _OperationResult(advanced=await _settle_review(claim, attempt, processed_seq), has_more=has_more)
    except ModelPricingMissingError as error:
        _block_missing_pricing(run.tenant_id, error)
        # The runtime can raise this after a provider call started; keep the claim then, because an earlier
        # effect may have committed.
        if not attempt.provider_dispatched:
            await abandon_maintenance_safely(claim, outcome="pricing_missing")
        return _OperationResult(halt_run=True)
    except asyncio.CancelledError:
        if not attempt.provider_dispatched:
            await abandon_maintenance_safely(claim, outcome="cancelled_before_dispatch")
        raise
    except Exception as error:  # noqa: BLE001 — independent operation progress must survive failure
        if not attempt.provider_dispatched:
            await abandon_maintenance_safely(claim, outcome="preparation_error")
        attempt.report(_ERROR_OUTCOMES[operation], level=logging.WARNING, exc_info=True, error=str(error))
        return _OperationResult(has_more=has_more)
    finally:
        current_maintenance_claim.reset(claim_context)


async def _has_claimable_work(run: _MaintenanceRun) -> bool:
    try:
        return await has_claimable_maintenance(run.conversation_id, run.user_id)
    except Exception as error:  # noqa: BLE001 — preserve the wake-up when its durable check is unavailable
        _record_outcome(
            run, "memory", "continuation_check_error", level=logging.WARNING, exc_info=True, error=str(error)
        )
        return True


async def _run_maintenance(run: _MaintenanceRun, local_generation: int) -> None:
    """Debounce, then run every maintenance operation for the conversation and wake up again while work remains."""
    my_generation = await _sync_generation_to_redis(run, local_generation)
    await asyncio.sleep(CREATION_DELAY_SECONDS)

    if not sleep_time_enabled(run.tenant_id):
        return
    if await _read_generation(run) != my_generation:
        for operation, _review in _MAINTENANCE_OPERATIONS:
            _record_outcome(run, operation, _SUPERSEDED_OUTCOMES[operation])
        return

    set_full_context(
        bearer_token=None,
        auth_principal=build_internal_proxy_principal(
            tenant_id=run.tenant_id,
            user_id=run.user_id,
            runtime_scope_snapshot=run.runtime_scope_snapshot,
        ),
    )
    set_current_tenant(run.tenant_id)
    try:
        db = await get_database()
    except Exception as error:  # noqa: BLE001 — report shared preparation failure
        for operation, _review in _MAINTENANCE_OPERATIONS:
            _record_outcome(
                run, operation, _ERROR_OUTCOMES[operation], level=logging.WARNING, exc_info=True, error=str(error)
            )
        return
    advanced = False
    has_more = False
    prepared_slices: dict[tuple[str, str | None, int, int], _PreparedReviewSlice] = {}
    for operation, review in _MAINTENANCE_OPERATIONS:
        if not sleep_time_enabled(run.tenant_id):
            return
        result = await _run_maintenance_operation(run, db, operation, review, prepared_slices=prepared_slices)
        if result.halt_run:
            return
        advanced |= result.advanced
        has_more |= result.has_more

    if advanced and (has_more or await _has_claimable_work(run)):
        _schedule_maintenance(replace(run, fresh_owner_activity=False))


def _schedule_maintenance(run: _MaintenanceRun) -> None:
    if not sleep_time_enabled(run.tenant_id):
        return
    # Increment the local counter synchronously so rapid back-to-back calls
    # always see an updated value before the background task starts.
    local_generation = _schedule_counter.get(run.coordination_key, 0) + 1
    _lru_touch(_schedule_counter, run.coordination_key, local_generation)
    fire_and_forget(_run_maintenance(run, local_generation), description="sleep-time maintenance")


def _is_fresh_owner_activity(tenant_id: str, user_id: str) -> bool:

    principal = get_auth_principal()
    return (
        principal is not None
        and principal.identity.kind == "human"
        and principal.delegated_actor is None
        and not principal.is_internal_proxy
        and principal.tenant_name == tenant_id
        and principal.user_id == user_id
    )


def schedule_memory_creation(conversation_id: str, user_id: str, tenant_id: str, agent_id: str | None = None) -> None:
    """Schedule memory and wiki maintenance after a completed request turn.

    Runs in the request's context: it captures the request's runtime scope snapshot for the background run and
    treats a direct human request from the conversation owner as fresh owner activity.
    """
    _schedule_maintenance(
        _MaintenanceRun(
            conversation_id=conversation_id,
            user_id=user_id,
            tenant_id=tenant_id,
            agent_id=agent_id,
            runtime_scope_snapshot=capture_current_runtime_scope_snapshot(),
            fresh_owner_activity=_is_fresh_owner_activity(tenant_id, user_id),
        )
    )


def schedule_maintenance_recovery(tenant_id: str, pending: Sequence[PendingMaintenance]) -> None:
    """Schedule maintenance for conversations the recovery scan found, each under its persisted runtime scope."""
    for conversation in pending:
        _schedule_maintenance(
            _MaintenanceRun(
                conversation_id=conversation.conversation_id,
                user_id=conversation.user_id,
                tenant_id=tenant_id,
                agent_id=conversation.agent_id,
                runtime_scope_snapshot=conversation.runtime_scope_snapshot,
                fresh_owner_activity=False,
            )
        )


async def _run_sleep_time_creation(
    *,
    conversation_id: str,
    user_id: str,
    outcome: OutcomeRecorder[MemoryReviewOutcome],
    prompt: str,
    current_memories: list[MemoryData],
    active_agent_id: str | None,
    on_provider_dispatch: Callable[[], None],
    maintenance_claim: MaintenanceClaim | None = None,
    partition: MemoryScopePartition,
) -> None:
    """Call the LLM and apply row-level memory operations.

    The caller binds usage attribution (the active agent, or MainAgent for user-scope-only reviews).
    ``on_provider_dispatch`` must be idempotent: the provider may report dispatch, and it is reported again once the
    call returns.
    """

    llm_service = ServiceRegistry.get("llm_service")
    resolved = await resolve_task_model("memory review", require_json_schema=True)
    response = await llm_service.create_chat_completion(
        messages=[{"role": "user", "content": prompt}],
        model=resolved.model,
        stream=False,
        # Pin background reasoning explicitly: this helper must never inherit a
        # chat-path reasoning default, whose change would silently move its
        # cost and latency budget.
        reasoning=background_reasoning_for_model(resolved.model),
        max_tokens=MEMORY_REVIEW_MAX_TOKENS,
        response_format=_build_memory_operation_schema(current_memories, active_agent_id=active_agent_id),
        tenant_id=get_tenant_id(),
        context=maintenance_usage_context(agent_id=active_agent_id),
        _on_provider_dispatch=on_provider_dispatch,
        _resolved_model=resolved,
    )
    on_provider_dispatch()

    raw_content = response.choices[0].message.content
    if not raw_content:
        outcome("skipped_empty_response")
        return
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
        if not await _memory_learning_enabled(user_id):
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
                    "Sleep-time dropped a memory operation that broke the shorthand contract",
                    event="sleep_time.shorthand_operation_rejected",
                    data={
                        "conversation": conversation_id,
                        "action": rejected.action,
                        "memory_id": rejected.id,
                        **exception_log_data(e),
                    },
                )
                if not operations:
                    outcome("skipped_invariant", level=logging.WARNING, scope_tag=scope_tag, error=repr(str(e)))
                    return
    except MemoryBudgetExceeded as e:
        outcome("skipped_oversize", level=logging.WARNING, scope_tag=scope_tag, error=repr(str(e)))
        return
    except ValueError as e:
        outcome("skipped_invariant", level=logging.WARNING, scope_tag=scope_tag, error=repr(str(e)))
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
            f"updated_at={json.dumps(iso_or_none(memory.updated_at, assume_utc=True))}; "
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
            valid_until = validate_memory_expiry(raw_valid_until, field_name=f"operation {index} valid_until")
        if scope == "agent":
            if active_agent_id is None:
                raise ValueError(f"operation {index} cannot use agent scope without an active agent")
            if agent_id != active_agent_id:
                raise ValueError(f"operation {index} agent_id must match the active agent")

        try:
            operation = MemoryOperation(
                action=raw_operation["action"],
                id=reviewed_memory.id if reviewed_memory is not None else None,
                expected_updated_at=reviewed_memory.updated_at if reviewed_memory is not None else None,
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


async def _select_archival_candidates(
    user_id: str,
    conversation_text: str,
    *,
    agent_id: str | None,
    on_provider_dispatch: Callable[[], None],
    partition: MemoryScopePartition | None = None,
) -> tuple[list[MemoryData], list[MemoryData]]:
    """Embed the conversation slice once and pick its nearest archival rows per scope.

    Returns ``(user_candidates, agent_candidates)``; the agent list is empty when
    no agent is active. A non-substantive (empty) slice yields no candidates —
    nothing to consolidate against, so the LLM sees core rows only. Embedding
    failures propagate so the cycle fails loudly rather than consolidating blind.
    """
    slice_text = conversation_text.strip()
    if not slice_text:
        return [], []

    embedding_query = _truncate_transcript_line(slice_text, ARCHIVAL_QUERY_TOKEN_BUDGET)
    if not embedding_query:
        return [], []

    embedding_model = await resolve_memory_embedding_model()
    embedding = await embed_memory_query(
        embedding_query, model=embedding_model, on_provider_dispatch=on_provider_dispatch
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


async def review_memory(
    *,
    conversation_id: str,
    user_id: str,
    agent_id: str | None,
    db: Any,
    conversation_text: str,
    outcome: OutcomeRecorder[MemoryReviewOutcome],
    on_provider_dispatch: Callable[[], None],
    maintenance_claim: MaintenanceClaim,
    partition: MemoryScopePartition,
) -> None:
    """Review one conversation slice against the user's memories, and the active agent's when one is captured.

    Without an agent only user scope is reviewed. With one, the prompt routes facts across user and agent scope.
    """
    if agent_id is None:
        user_core = await list_core_memories(user_id, scope="user", partition=partition)
        agent_core: list[MemoryData] = []
        agent = None
    else:
        agent_label, user_core, agent_core = await asyncio.gather(
            _resolve_agent_label(db, agent_id),
            list_core_memories(user_id, scope="user", partition=partition),
            list_core_memories(user_id, scope="agent", agent_id=agent_id, partition=partition),
        )
        agent = _ReviewAgent(agent_id=agent_id, label=agent_label)
    user_archival, agent_archival = await _select_archival_candidates(
        user_id,
        conversation_text,
        agent_id=agent_id,
        on_provider_dispatch=on_provider_dispatch,
        partition=partition,
    )

    current_memories = [*user_core, *user_archival, *agent_core, *agent_archival]
    prompt = _build_memory_review_prompt(
        current_memories=current_memories, conversation_text=conversation_text, agent=agent
    )
    await _run_sleep_time_creation(
        conversation_id=conversation_id,
        user_id=user_id,
        outcome=outcome,
        prompt=prompt,
        current_memories=current_memories,
        active_agent_id=agent_id,
        on_provider_dispatch=on_provider_dispatch,
        maintenance_claim=maintenance_claim,
        partition=partition,
    )


def _count_transcript_tokens(text: str) -> int:

    # LiteLLM's default tokenizer (empty model id): the transcript budget is sized before the model is resolved.
    count = count_local_tokens(model="", text=text)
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


def _format_part_line(part: ConversationPartData) -> str | None:
    if part.part_type in _FILTERED_PART_TYPES or part.status in _FILTERED_PART_STATUSES or not part.content:
        return None
    display_type = "agent" if part.part_type == AGENT_TEXT_PART_TYPE else part.part_type
    label = f"{display_type} [{part.started_at.isoformat()}]" if part.started_at is not None else display_type
    return f"{label}: {part.content}"


def _select_review_parts(parts: list[ConversationPartData]) -> tuple[list[ConversationPartData], int | None]:
    """Keep the oldest unprocessed prefix that fits one review window."""
    selected: list[ConversationPartData] = []
    remaining_tokens = SLEEP_TIME_TRANSCRIPT_TOKEN_BUDGET
    newline_tokens = _count_transcript_tokens("\n")
    has_line = False
    for part in parts:
        if part.status == "streaming":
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


def _format_parts(parts: list[ConversationPartData]) -> str:
    """Render the review transcript within the token budget.

    Citation expansion runs after ``_select_review_parts``, so a selected part can grow; each line is budgeted again
    and the first line that no longer fits keeps its head and tail.
    """
    lines = [line for part in parts if (line := _format_part_line(part)) is not None]

    selected: list[str] = []
    remaining_tokens = SLEEP_TIME_TRANSCRIPT_TOKEN_BUDGET
    newline_tokens = _count_transcript_tokens("\n")
    for line in lines:
        separator_tokens = newline_tokens if selected else 0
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
    return "\n".join(selected)
