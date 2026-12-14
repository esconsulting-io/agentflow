"""Agent-owned memory retrieval policy and its per-run resolution."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

# The tools that read or change the user's stored memories. A run with memory off is not offered them.
MEMORY_TOOL_NAMES = frozenset({"save_memory", "recall_memory", "forget_memory"})


class MemoryPolicy(BaseModel):
    """Default memory retrieval and injection controls for one agent."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    archival_auto_recall: bool = False
    conversation_auto_recall: bool = False
    min_score: float = Field(
        default=0.25, ge=0.0, description="Minimum semantic similarity for archival memory recall."
    )
    archival_limit: int = Field(
        default=10,
        ge=1,
        le=50,
        description="Maximum archival search/auto-recall matches and maximum rows per empty-query memory listing page.",
    )
    conversation_limit: int = Field(default=1, ge=1, le=5)
    conversation_max_chars: int = Field(default=3000, ge=500, le=12000)
    include_user_core: bool = True
    include_agent_core: bool = True
