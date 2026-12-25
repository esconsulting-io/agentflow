"""Message roles and transient turn markers shared by replay and provider dispatch."""

from enum import Enum
from typing import Any

# Key stamped on parent-agent continuation messages injected mid-task into a
# sub-agent's working history (see ``Agent`` injection loop). The LLM layer
# strips it before the provider call; hydration retention reads it to tell a
# system-authored continuation from a real user turn. Defined on this low,
# dependency-free module so both the LLM layer and the agents layer can import
# it without an import cycle.
INJECTED_CONTINUATION_KEY = "_injected_continuation"

# Internal timestamp stamped on the in-memory user-turn message after the raw
# user part is persisted. The prompt mixin uses it to render the live turn with
# the same compact ``<sent_at/>`` anchor the history rebuilder will emit on the
# next request. The LLM layer strips it before provider dispatch.
USER_TURN_STARTED_AT_KEY = "_user_turn_started_at"

# Internal marker on temporary trailing system messages carrying current-turn
# runtime context or steering feedback. Prompt-cache placement skips them
# because they are deliberately outside the persisted history prefix; provider
# dispatch strips the marker like the other internal message keys.
ACTIVE_TURN_RUNTIME_CONTEXT_KEY = "_active_turn_runtime_context"

# Internal sidecar on the artifact validation message the next model call must answer: the
# rejected artifact exactly as the model wrote it ("" when none is quoted). The request
# builder renders it after the message for that one call; it is never stored in conversation
# history, summarized or replayed, and the LLM layer strips it before dispatch.
PENDING_ARTIFACT_CORRECTION_KEY = "_pending_artifact_correction"

# Sidecar key stamped on the system message dict by the prompt mixin when the
# system prompt has stable prefixes followed by per-user/session-volatile text.
# Its value is an int offset, or a tuple of int offsets, into the joined
# ``content`` string. The Anthropic cache helper is the sole reader: it splits
# ``content`` at these offsets so stable prefixes become cross-user or
# tenant-shareable cached blocks and per-user identity/memory stays outside
# them. Every dispatch path strips the key before the provider call. Defined on
# this low, dependency-free module so both the LLM layer and the agents layer can
# import it without an import cycle.
SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY = "_cache_breakpoint_offset"


class MessageRole(str, Enum):
    """Standard roles used in chat messages."""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


def normalize_role(role: Any) -> str:
    """Extract the string value from a role (enum or plain string).

    Handles MessageRole enums, arbitrary enums with a ``.value`` attribute,
    and plain strings uniformly.
    """
    if hasattr(role, "value"):
        role = role.value
    return str(role)


def active_turn_system_message(content: str) -> dict[str, Any]:
    """Build temporary steering that must remain after the current user turn."""
    return {
        "role": MessageRole.SYSTEM,
        "content": content,
        ACTIVE_TURN_RUNTIME_CONTEXT_KEY: True,
    }
