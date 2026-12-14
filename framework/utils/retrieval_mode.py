"""When agents search knowledge, independently of what they may access."""

from collections.abc import Collection
from typing import Literal, cast

# The published automatic and both values both enable prefetch. Neither disables
# assigned tools; retain the existing wire values for saved agents and run payloads.
RetrievalMode = Literal["automatic", "tool_calls", "both"]
DEFAULT_RETRIEVAL_MODE: RetrievalMode = "tool_calls"
RETRIEVAL_MODES = ("automatic", "tool_calls", "both")
# view_file also reads ordinary attachments; its source resolver owns KB authorization.
KB_RETRIEVAL_TOOL_NAMES = frozenset({"retrieval", "read_kb_document"})


def validate_retrieval_mode(value: object) -> RetrievalMode:
    if not isinstance(value, str) or value not in RETRIEVAL_MODES:
        raise ValueError("retrieval_mode must be 'automatic', 'tool_calls', or 'both'")
    return cast(RetrievalMode, value)


def resolve_retrieval_mode(configured: RetrievalMode, override: RetrievalMode | None) -> RetrievalMode:
    return validate_retrieval_mode(configured if override is None else override)


def validate_retrieval_tool_access(
    mode: RetrievalMode, kb_ids: Collection[str] | None, tool_names: Collection[str]
) -> None:
    if mode == "tool_calls" and kb_ids and "retrieval" not in tool_names:
        raise ValueError("Tool calls only requires the retrieval tool; enable it in the agent and run tool selection")
