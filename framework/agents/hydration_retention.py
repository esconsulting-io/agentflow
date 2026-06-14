"""Evict stale tool-result payloads from in-memory conversation history.

For tools that declare ``evictable=True`` on their ``@tool`` decorator (and
sub-agents declared with ``@sub_agent``, which default to evictable) whose
response sits in working memory past the next user turn, the inlined payload is
replaced with a stub. The underlying source (cache row, skill table, KB index,
file) is unchanged, so the model can re-fetch on demand. The audit trail
(``conversation_parts`` and the timeline UI) is never mutated.
"""

from typing import Any

from framework.agents.conversation_memory import ConversationMemoryManager
from framework.database.connection import get_current_tenant
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import (
    INJECTED_CONTINUATION_KEY,
    MessageRole,
    normalize_role,
)
from framework.registry import tool_registry

logger = get_logger()

HYDRATION_TTL_USER_TURNS = 1
EVICTION_SIZE_THRESHOLD = 1000

_STUB_MARKER = "[Evicted "


def _build_stub(tool_name: str, call_id: str) -> str:
    return f"[Evicted {tool_name} result. To re-fetch, call get_cached_result with cache_id='{call_id}'.]"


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
    *,
    conversation_id: str | None = None,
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
    tools and sub-agents are checked. ``conversation_id`` is included in
    eviction log records for traceability.
    """
    if not history:
        return history

    tenant_id = get_current_tenant()

    user_turn_suffix_counts = [0] * len(history)
    running = 0
    for idx in range(len(history) - 1, -1, -1):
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

        payload_size_bytes = len(content.encode("utf-8"))
        history[idx] = {**message, "content": _build_stub(tool_name, call_id)}
        log_data: dict[str, Any] = {
            "tool_name": tool_name,
            "evicted_after_user_turns": user_turns_after,
            "payload_size_bytes": payload_size_bytes,
            "tool_call_id": call_id,
        }
        if conversation_id:
            log_data["conversation_id"] = conversation_id
        logger.info("Evicting stale tool-result hydration from history", data=log_data)

    return history
