"""Durable knowledge-base authority for unattended goal turns."""

from __future__ import annotations

from typing import Any

from framework.knowledge.scope_policy import KnowledgeBaseScopeProjection

GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY = "agentflow_knowledge_base_scope"


def goal_knowledge_base_scope_payload(context: KnowledgeBaseScopeProjection) -> dict[str, Any]:
    """Serialize one immutable KB authority into goal-owned metadata."""

    return context.to_payload()


def goal_knowledge_base_scope_from_metadata(metadata: dict[str, Any]) -> KnowledgeBaseScopeProjection | None:
    """Restore a persisted KB authority, rejecting malformed snapshots."""

    raw_context = metadata.get(GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY)
    if raw_context is None:
        return None
    return KnowledgeBaseScopeProjection.from_payload(raw_context)


__all__ = [
    "GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY",
    "goal_knowledge_base_scope_from_metadata",
    "goal_knowledge_base_scope_payload",
]
