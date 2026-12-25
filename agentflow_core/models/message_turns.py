"""Classify replayed user-role messages for compaction, hydration and file selection."""

from typing import Any

from agentflow_core.context.message_roles import INJECTED_CONTINUATION_KEY, MessageRole, normalize_role
from agentflow_core.context.system_context import is_system_event_message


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
