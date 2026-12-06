"""Agent-owned memory retrieval policy and its per-run resolution."""

from typing import Any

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


_MEMORY_OFF_POLICY = MemoryPolicy(
    archival_auto_recall=False,
    conversation_auto_recall=False,
    include_user_core=False,
    include_agent_core=False,
)


def effective_memory_policy(
    agent_policy: MemoryPolicy,
    request_override: MemoryPolicy | None,
    principal: Any,
    *,
    memory_enabled: bool,
) -> MemoryPolicy:
    """The policy one agent run uses.

    The request override replaces the agent's policy; the result is bounded by the principal's scoped maximum.
    With memory off for the run, nothing is recalled or injected.
    """
    from framework.execution.scoped_runtime import (  # noqa: PLC0415  # LAYER-1: cycle via framework.execution.scoped_runtime
        constrain_runtime_memory_policy,
    )

    if not memory_enabled:
        return _MEMORY_OFF_POLICY
    return constrain_runtime_memory_policy(
        request_override if request_override is not None else agent_policy,
        principal,
    )
