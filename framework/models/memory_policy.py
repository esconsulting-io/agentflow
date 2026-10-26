"""Agent-owned memory retrieval policy."""

from pydantic import BaseModel, ConfigDict, Field


class MemoryPolicy(BaseModel):
    """Default memory retrieval and injection controls for one agent."""

    model_config = ConfigDict(extra="forbid")

    archival_auto_recall: bool = False
    conversation_auto_recall: bool = False
    min_score: float = Field(
        default=0.25, ge=0.0, description="Minimum semantic similarity for archival memory recall."
    )
    archival_limit: int = Field(default=10, ge=1, le=50)
    conversation_limit: int = Field(default=1, ge=1, le=5)
    conversation_max_chars: int = Field(default=3000, ge=500, le=12000)
    include_user_core: bool = True
    include_agent_core: bool = True


def resolve_memory_policy(
    explicit_policy: MemoryPolicy | None,
    agent_policy: MemoryPolicy,
    *,
    memory_enabled: bool,
) -> MemoryPolicy:
    """Resolve request override -> agent default, bounded by the user privacy switch."""
    if not memory_enabled:
        return MemoryPolicy(
            archival_auto_recall=False,
            conversation_auto_recall=False,
            include_user_core=False,
            include_agent_core=False,
        )
    return explicit_policy if explicit_policy is not None else agent_policy
