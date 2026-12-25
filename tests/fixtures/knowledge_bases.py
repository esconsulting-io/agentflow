"""Construct an unpersisted ``KnowledgeBase`` for a test from its settings fields."""

from __future__ import annotations

from typing import Any

from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.knowledge.kb_config import KnowledgeBaseSettings
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.plugins.contracts import ScopeRef


def make_knowledge_base(
    name: str = "kb",
    description: str = "test",
    *,
    tenant: str = "tenant-a",
    is_public: bool = False,
    created_by_user_id: str | None = None,
    owner_scope: ScopeRef | None = None,
    kb_metadata: dict[str, Any] | None = None,
    kb_id: str | None = None,
    **settings: Any,
) -> KnowledgeBase:
    """A KB with ``settings`` (``KnowledgeBaseSettings`` fields), embedded with the platform default model.

    A ``None`` setting takes the field default (every nullable field defaults to ``None``). A contextual model
    indexes the ``context`` vector field, as creation stores it. The rest are validated as a stored config would be.
    """
    settings = {key: value for key, value in settings.items() if value is not None}
    if settings.get("contextual_model") and "context" not in settings.get("multi_vector_fields", []):
        settings["multi_vector_fields"] = [*settings.get("multi_vector_fields", []), "context"]
    settings.setdefault("embedding_model", DEFAULT_EMBEDDING_MODEL)
    return KnowledgeBase(
        name,
        description,
        tenant=tenant,
        settings=KnowledgeBaseSettings.model_validate(settings, strict=False),
        is_public=is_public,
        created_by_user_id=created_by_user_id,
        owner_scope=owner_scope,
        kb_metadata=kb_metadata,
        kb_id=kb_id,
    )


def stored_config(**settings: Any) -> dict[str, Any]:
    """The row config the runtime stores for a KB with ``settings``, for tests that seed rows directly."""
    from agentflow_core.knowledge.kb_persistence import build_kb_config_dict

    return build_kb_config_dict(make_knowledge_base(**settings))
