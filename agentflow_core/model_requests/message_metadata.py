"""Framework-only provenance carried by transcript messages, never by providers."""

from agentflow_core.citations.keys import (
    CITATION_AUTHORITY_METADATA_KEY,
    CITATION_CONTENT_FORMAT_KEY,
    CITATION_SOURCE_HINT_KEY,
)

REASONING_PROVENANCE_KEY = "reasoning_provenance"
NATIVE_COMPACTION_KEY = "native_compaction"

# Reserved key carrying a message's source conversation-part seq on the
# message dict itself. ``None``/absent means "no DB part seq" (a freshly
# appended user turn, an injected summary, a synthesized placeholder). It is
# an internal bookkeeping field for memory compaction / checkpoint coverage —
# it must NEVER reach an LLM request payload.
SEQ_KEY = "_seq"
TOOL_IMAGE_BLOCKS_KEY = "_tool_image_blocks"
HISTORY_BOOKKEEPING_KEYS = frozenset({SEQ_KEY, CITATION_SOURCE_HINT_KEY})
MESSAGE_PROVENANCE_KEYS = HISTORY_BOOKKEEPING_KEYS | {
    CITATION_AUTHORITY_METADATA_KEY,
    CITATION_CONTENT_FORMAT_KEY,
    TOOL_IMAGE_BLOCKS_KEY,
}
