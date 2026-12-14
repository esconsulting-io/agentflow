"""Evict stale tool-result payloads from in-memory conversation history, in batches.

A tool result is *stale* when its tool declares ``evictable=True`` on its ``@tool``
decorator (sub-agents declared with ``@sub_agent`` default to evictable), it is at
least ``EVICTION_SIZE_THRESHOLD`` characters, ``HYDRATION_TTL_USER_TURNS`` or more
real user turns follow it, and it is not a cached-tool summary. Evicting replaces
its inlined payload with a stub naming ``get_cached_result``; the underlying source
(cache row, skill table, KB index, file) and the audit trail (``conversation_parts``
and the timeline UI) are never mutated.

Replacing a result changes every byte after it, so every token from that point to
the end of the request leaves the provider's prompt cache. Each history scope (the
root conversation, or one delegated sub-agent scope) therefore persists a single
watermark: every stale result whose source seq is at or below it replays as a stub,
and every other result replays in full, so a replayed turn renders the same bytes
on every request until the next batch. The watermark advances only at the start of
a user turn, when the batch pays for the cache it breaks, and at compaction, which
rewrites the request anyway. A batch evicts every pending stale result at once.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
import json
from typing import TYPE_CHECKING, Any, Literal

from framework.context.system_context import is_system_event_message
from framework.database.connection import get_current_tenant
from framework.execution_contract import CACHED_TOOL_RESULT_KEY
from framework.llm._prompt_cache import history_cache_ttl_seconds
from framework.llm.message_seq import message_seq
from framework.llm.model_registry import get_canonical_model_id, get_model_spec
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import INJECTED_CONTINUATION_KEY, MessageRole, normalize_role
from framework.observability.metrics import safe_histogram, safe_increment
from framework.services.conversation_service import ConversationService
from framework.tools.registry import tool_registry
from framework.tools.result_serialization import tool_result_artifact_ids

if TYPE_CHECKING:
    from framework.agents.conversation_memory import ConversationMemoryManager

logger = get_logger()

HYDRATION_TTL_USER_TURNS = 3
EVICTION_SIZE_THRESHOLD = 5000

# A turn-start batch must remove at least this many tokens, and at least this
# fraction of the tokens it forces the provider to re-process after the earliest
# evicted result. Models whose cached reads cost at most
# ``LOW_CACHED_READ_PRICE_RATIO`` of their input price save less per later
# request, so they require the larger fraction.
EVICTION_MIN_REMOVED_TOKENS = 20_000
EVICTION_RESENT_FRACTION = Decimal("0.5")
EVICTION_RESENT_FRACTION_LOW_READ_PRICE = Decimal("1.0")
LOW_CACHED_READ_PRICE_RATIO = Decimal("0.05")

_STUB_MARKER = "[Evicted "

EvictionTrigger = Literal["removable_tokens", "cache_expired", "compaction"]


@dataclass(frozen=True, slots=True)
class EvictionBatch:
    """One batch that advanced a scope's watermark."""

    trigger: EvictionTrigger
    evicted: int
    removed_tokens: int


def _build_stub(tool_name: str, call_id: str, *, artifact_ids: list[str] | None = None) -> str:
    artifact_hint = f" artifact_ids={json.dumps(artifact_ids, ensure_ascii=False)}." if artifact_ids is not None else ""
    return (
        f"[Evicted {tool_name} result. To re-fetch, call get_cached_result with cache_id='{call_id}'.{artifact_hint}]"
    )


def is_active_eviction_stub(history: Iterable[Mapping[str, Any]], cache_id: str) -> bool:
    """Return whether *cache_id* names an eviction stub in active history.

    This is deliberately request-scoped: the rebuilt durable history remains
    authoritative, while the current turn's in-memory stub is the only signal
    that a ``get_cached_result`` call was caused by hydration eviction.
    """
    if not cache_id:
        return False
    for message in history:
        if normalize_role(message.get("role")) != MessageRole.TOOL.value:
            continue
        tool_call_id = message.get("tool_call_id")
        if tool_call_id != cache_id and not cache_id.startswith("art_"):
            continue
        content = message.get("content")
        if not isinstance(content, str) or not content.startswith(_STUB_MARKER):
            continue
        if message.get("tool_call_id") == cache_id and f"cache_id='{cache_id}'" in content:
            return True
        if not cache_id.startswith("art_"):
            continue
        _, separator, encoded_ids = content.partition(" artifact_ids=")
        if not separator or not encoded_ids.endswith(".]"):
            continue
        try:
            artifact_ids = json.loads(encoded_ids[:-2])
        except json.JSONDecodeError:
            continue
        if isinstance(artifact_ids, list) and cache_id in artifact_ids:
            return True
    return False


def counts_as_user_turn(message: dict[str, Any]) -> bool:
    """A user-role message ages tool hydration only if it is a *real* user turn.

    Durable system-event rows replay as user-role messages (provider
    compatibility) and parent-agent continuation injections are stamped as
    such; neither is a fresh user turn, so neither should evict a sub-agent's
    own in-flight tool results past the TTL.
    """
    if normalize_role(message.get("role")) != MessageRole.USER.value:
        return False
    if message.get(INJECTED_CONTINUATION_KEY):
        return False
    return not is_system_event_message(message)


def evictable_tool_results(history: list[dict[str, Any]]) -> list[int]:
    """Return the positions of tool results that eviction may stub and that still carry their payload.

    Evictability resolves against global decorator-registered tools, sub-agents
    declared with ``@sub_agent``, and the active tenant's user-created tools.
    The active tenant is read from the request contextvar (set by Auth0
    middleware); when no tenant is set — unit tests, scripts — only global
    tools and sub-agents are checked. A result without a durable source seq is
    never evictable: no watermark can record it.
    """
    tenant_id = get_current_tenant()
    evictable: list[int] = []
    for idx, message in enumerate(history):
        if not isinstance(message, dict):
            continue
        if normalize_role(message.get("role")) != MessageRole.TOOL.value:
            continue
        tool_name = message.get("name")
        if not isinstance(tool_name, str):
            continue
        if not tool_registry.is_evictable(tool_name, tenant_id):
            continue
        if isinstance(message.get(CACHED_TOOL_RESULT_KEY), dict) and message[CACHED_TOOL_RESULT_KEY]:
            continue
        content = message.get("content")
        if not isinstance(content, str) or content.startswith(_STUB_MARKER):
            continue
        if len(content) < EVICTION_SIZE_THRESHOLD:
            continue
        call_id = message.get("tool_call_id")
        if not isinstance(call_id, str) or not call_id:
            continue
        if message_seq(message) is None:
            continue
        evictable.append(idx)
    return evictable


def stale_tool_results(history: list[dict[str, Any]]) -> list[int]:
    """Return the evictable results that ``HYDRATION_TTL_USER_TURNS`` or more real user turns follow."""
    user_turns_after = [0] * len(history)
    running = 0
    for idx in reversed(range(len(history))):
        user_turns_after[idx] = running
        message = history[idx]
        if isinstance(message, dict) and counts_as_user_turn(message):
            running += 1
    return [idx for idx in evictable_tool_results(history) if user_turns_after[idx] >= HYDRATION_TTL_USER_TURNS]


def _pending_tool_results(history: list[dict[str, Any]]) -> list[int]:
    """Stale results a batch can evict without its watermark covering a result that is not stale.

    The watermark is a seq threshold, so a batch stops below the lowest seq of any
    evictable result that is still too young.
    """
    stale = stale_tool_results(history)
    stale_set = set(stale)
    young_seqs = [message_seq(history[idx]) for idx in evictable_tool_results(history) if idx not in stale_set]
    lowest_young = min((seq for seq in young_seqs if seq is not None), default=None)
    return [
        idx
        for idx in stale
        if lowest_young is None or (seq := message_seq(history[idx])) is not None and seq < lowest_young
    ]


def _stubbed(message: dict[str, Any]) -> dict[str, Any]:
    content = message["content"]
    try:
        serialized_payload = json.loads(content)
    except json.JSONDecodeError:
        artifact_ids = None
    else:
        artifact_ids = tool_result_artifact_ids(serialized_payload)
    return {**message, "content": _build_stub(message["name"], message["tool_call_id"], artifact_ids=artifact_ids)}


def replay_tool_result_evictions(history: list[dict[str, Any]], evicted_through_seq: int | None) -> None:
    """Stub every evictable result at or below the scope's watermark, in place, whatever its age.

    A batch only advances the watermark over results that were stale, so replay
    depends on the persisted parts and the watermark alone: a result never returns
    to full content, and none is stubbed without a batch.

    Matching message dicts are replaced with new dicts, so callers sharing the
    originals (e.g. the cached history snapshot in ``history_rebuilder``) are
    unaffected. Idempotent.
    """
    if evicted_through_seq is None:
        return
    for idx in evictable_tool_results(history):
        seq = message_seq(history[idx])
        if seq is not None and seq <= evicted_through_seq:
            history[idx] = _stubbed(history[idx])


def _cached_read_price_is_low(model: str) -> bool:
    """Whether the catalog prices this model's cached input at most ``LOW_CACHED_READ_PRICE_RATIO`` of input.

    A model with no published cached-input price has no cheaper cached read.
    """
    spec = get_model_spec(model)
    rates = spec.cost_per_1k_tokens if spec is not None else None
    if rates is None:
        return False
    cached = rates.get("cached")
    uncached = rates.get("input")
    if cached is None or uncached is None or uncached <= 0:
        return False
    return cached / uncached <= LOW_CACHED_READ_PRICE_RATIO


async def _apply_batch(
    history: list[dict[str, Any]],
    evicted_history: list[dict[str, Any]],
    pending: list[int],
    *,
    conversation_id: str,
    scope_key: str | None,
    trigger: EvictionTrigger,
    removed_tokens: int,
) -> EvictionBatch:
    through_seq = max(seq for idx in pending if (seq := message_seq(history[idx])) is not None)
    await ConversationService.advance_tool_result_eviction_watermark(conversation_id, scope_key, through_seq)
    for idx in pending:
        safe_increment(
            "context_ledger.events",
            tags=["decision:eviction", "outcome:applied"],
            include_tenant=False,
        )
        safe_histogram(
            "context_ledger.evicted_payload_bytes",
            float(len(history[idx]["content"].encode("utf-8"))),
            tags=["decision:eviction", "outcome:applied"],
            include_tenant=False,
        )
        history[idx] = evicted_history[idx]
    logger.info(
        "Evicted a batch of stale tool results from history",
        event="hydration_retention.batch_evicted",
        data={
            "conversation_id": conversation_id,
            "scope_key": scope_key,
            "trigger": trigger,
            "evicted_results": len(pending),
            "evicted_through_seq": through_seq,
            "removed_tokens": removed_tokens,
        },
    )
    return EvictionBatch(trigger=trigger, evicted=len(pending), removed_tokens=removed_tokens)


async def evict_tool_results_at_turn_start(
    history: list[dict[str, Any]],
    *,
    conversation_id: str,
    scope_key: str | None,
    model: str,
    memory_manager: "ConversationMemoryManager",
) -> EvictionBatch | None:
    """Replay the scope's evictions, then evict every pending stale result if a batch pays.

    ``history`` must end with the turn's new user message. Token counts are what
    ``model`` receives: each tool result fitted to its budget, then counted with the
    memory manager's tokenizer. A batch runs when any of these holds:

    - the request is over the compaction trigger, so compaction is about to rewrite it;
    - the tokens it removes reach ``max(EVICTION_MIN_REMOVED_TOKENS, fraction × A)``,
      where ``A`` is every token re-sent from the earliest evicted result to the end
      of the evicted history;
    - the provider's history cache has expired: more than the model's history cache
      TTL has passed, on the database clock, since the conversation last dispatched
      a request to this model. The dispatch ledger is conversation-wide, so another
      scope's requests to the same model count as warming it. Models without a
      published TTL never take this branch.
    """
    if not evictable_tool_results(history):
        return None
    evicted_through_seq = await ConversationService.get_tool_result_eviction_watermark(conversation_id, scope_key)
    replay_tool_result_evictions(history, evicted_through_seq)
    pending = _pending_tool_results(history)
    if not pending:
        return None

    evicted_history = list(history)
    for idx in pending:
        evicted_history[idx] = _stubbed(history[idx])
    sent_tokens = await memory_manager.count_sent_history_tokens(history, model=model)
    removed_tokens = sent_tokens - await memory_manager.count_sent_history_tokens(evicted_history, model=model)
    batch_args: dict[str, Any] = {
        "conversation_id": conversation_id,
        "scope_key": scope_key,
        "removed_tokens": removed_tokens,
    }

    _context_window, compaction_trigger_tokens = memory_manager.config.compaction_limit_for(model)
    if sent_tokens > compaction_trigger_tokens:
        return await _apply_batch(history, evicted_history, pending, trigger="compaction", **batch_args)

    resent_tokens = await memory_manager.count_sent_history_tokens(evicted_history[pending[0] :], model=model)
    fraction = EVICTION_RESENT_FRACTION_LOW_READ_PRICE if _cached_read_price_is_low(model) else EVICTION_RESENT_FRACTION
    if removed_tokens >= max(EVICTION_MIN_REMOVED_TOKENS, fraction * resent_tokens):
        return await _apply_batch(history, evicted_history, pending, trigger="removable_tokens", **batch_args)

    ttl_seconds = history_cache_ttl_seconds(model)
    if ttl_seconds is not None:
        # The dispatch ledger records the model under the same identity.
        dispatched_model = get_canonical_model_id(model) or model
        idle_seconds = await ConversationService.seconds_since_last_model_dispatch(conversation_id, dispatched_model)
        if idle_seconds is not None and idle_seconds > ttl_seconds:
            return await _apply_batch(history, evicted_history, pending, trigger="cache_expired", **batch_args)
    return None


async def evict_tool_results_for_compaction(
    history: list[dict[str, Any]],
    *,
    conversation_id: str,
    scope_key: str | None,
    model: str,
    memory_manager: "ConversationMemoryManager",
    compaction_forced: bool,
) -> EvictionBatch | None:
    """Evict every pending stale result before a compaction rewrites the request.

    ``history`` is the run's working history, whose earlier evictions were
    replayed at turn start. Unless the caller forces compaction, the batch runs
    only when the history is over the compaction trigger, which is when the
    memory manager compacts it.
    """
    pending = _pending_tool_results(history)
    if not pending:
        return None
    sent_tokens = await memory_manager.count_sent_history_tokens(history, model=model)
    _context_window, compaction_trigger_tokens = memory_manager.config.compaction_limit_for(model)
    if not compaction_forced and sent_tokens <= compaction_trigger_tokens:
        return None
    evicted_history = list(history)
    for idx in pending:
        evicted_history[idx] = _stubbed(history[idx])
    return await _apply_batch(
        history,
        evicted_history,
        pending,
        conversation_id=conversation_id,
        scope_key=scope_key,
        trigger="compaction",
        removed_tokens=sent_tokens - await memory_manager.count_sent_history_tokens(evicted_history, model=model),
    )
