"""Evict stale tool-result payloads from in-memory conversation history.

For tools that declare ``evictable=True`` on their ``@tool`` decorator (and
sub-agents declared with ``@sub_agent``, which default to evictable), a response
that has aged past ``HYDRATION_TTL_USER_TURNS`` real user turns and is at least
``EVICTION_SIZE_THRESHOLD`` characters has its inlined payload replaced with a
stub. Those two constants are the only statement of the thresholds — prose that
repeats their values drifts the moment one is tuned. The underlying source
(cache row, skill table, KB index, file) is unchanged, so the model can re-fetch
on demand. The audit trail (``conversation_parts`` and the timeline UI) is never
mutated.
"""

from collections.abc import Iterable, Mapping
import json
from typing import Any

from framework.agents.conversation_memory import ConversationMemoryManager
from framework.database.connection import get_current_tenant
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import (
    CACHED_TOOL_RESULT_KEY,
    INJECTED_CONTINUATION_KEY,
    MessageRole,
    normalize_role,
)
from framework.observability.metrics import safe_histogram, safe_increment
from framework.registry import tool_registry
from framework.tools.result_serialization import tool_result_artifact_ids

logger = get_logger()

HYDRATION_TTL_USER_TURNS = 3
EVICTION_SIZE_THRESHOLD = 5000

_STUB_MARKER = "[Evicted "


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


def _counts_as_user_turn(message: dict[str, Any]) -> bool:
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
    return not ConversationMemoryManager._is_system_event_message(message)


def evict_stale_tool_results(
    history: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Rewrite evictable tool-response payloads separated from the tail by
    ``HYDRATION_TTL_USER_TURNS`` or more user turns. The list is mutated in
    place; the matching message dicts are replaced with new dicts so callers
    that share references to the originals (e.g. the cached history snapshot
    in ``history_rebuilder``) are unaffected. Idempotent.

    Evictability resolves against global decorator-registered tools, sub-agents
    declared with ``@sub_agent``, and the active tenant's user-created tools.
    The active tenant is read from the request contextvar (set by Auth0
    middleware); when no tenant is set — unit tests, scripts — only global
    tools and sub-agents are checked.
    """
    if not history:
        return history

    tenant_id = get_current_tenant()

    user_turn_suffix_counts = [0] * len(history)
    running = 0
    for idx in reversed(range(len(history))):
        user_turn_suffix_counts[idx] = running
        message = history[idx]
        if isinstance(message, dict) and _counts_as_user_turn(message):
            running += 1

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
        if not isinstance(content, str):
            continue
        if content.startswith(_STUB_MARKER):
            continue
        if len(content) < EVICTION_SIZE_THRESHOLD:
            continue
        user_turns_after = user_turn_suffix_counts[idx]
        if user_turns_after < HYDRATION_TTL_USER_TURNS:
            continue
        call_id = message.get("tool_call_id")
        if not isinstance(call_id, str) or not call_id:
            continue

        try:
            serialized_payload = json.loads(content)
        except json.JSONDecodeError:
            artifact_ids = None
        else:
            artifact_ids = tool_result_artifact_ids(serialized_payload)
        payload_size_bytes = len(content.encode("utf-8"))
        history[idx] = {**message, "content": _build_stub(tool_name, call_id, artifact_ids=artifact_ids)}
        safe_increment(
            "context_ledger.events",
            tags=["decision:eviction", "outcome:applied"],
            include_tenant=False,
        )
        safe_histogram(
            "context_ledger.evicted_payload_bytes",
            float(payload_size_bytes),
            tags=["decision:eviction", "outcome:applied"],
            include_tenant=False,
        )
        log_data: dict[str, Any] = {
            "tool_name": tool_name,
            "tool_call_id": call_id,
            "evicted_after_user_turns": user_turns_after,
            "payload_size_bytes": payload_size_bytes,
        }
        logger.info("Evicting stale tool-result hydration from history", data=log_data)

    return history
