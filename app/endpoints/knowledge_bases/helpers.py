"""Helper functions for knowledge base endpoints."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from app.endpoints.principal_guards import is_tenant_admin_user_principal
from app.middleware.auth0_middleware import Auth0User
from framework.knowledge.access_policy import can_read_knowledge_base as _can_read_knowledge_base
from framework.knowledge.kb_lookup import (
    list_knowledge_bases,
    load_knowledge_base,
    load_knowledge_base_by_name,
)
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.services.access_control_service import verify_conversation_access
from framework.services.conversation_service import ConversationService

logger = get_logger()


async def _is_tenant_admin(current_user: Auth0User) -> bool:
    return await is_tenant_admin_user_principal(
        current_user,
        detail="Tenant admin permission required for this knowledge base operation.",
    )


async def can_read_knowledge_base(kb: KnowledgeBase, current_user: Auth0User) -> bool:
    """Return whether the principal may read this KB within the current tenant DB."""
    return _can_read_knowledge_base(
        kb,
        user_id=current_user.auth0_user_id,
        is_tenant_admin=await _is_tenant_admin(current_user),
    )


async def can_write_knowledge_base(kb: KnowledgeBase, current_user: Auth0User) -> bool:
    """Return whether the principal may mutate this KB within the current tenant DB."""
    if kb.created_by_user_id is not None and kb.created_by_user_id == current_user.auth0_user_id:
        return True
    return await _is_tenant_admin(current_user)


async def get_authorized_kb_from_database(
    kb_id: str,
    current_user: Auth0User,
    *,
    write: bool = False,
) -> KnowledgeBase:
    """Load a KB and enforce same-tenant owner/public/admin access."""
    kb = await get_kb_from_database(kb_id)
    if write:
        allowed = await can_write_knowledge_base(kb, current_user)
    else:
        allowed = await can_read_knowledge_base(kb, current_user)
    if not allowed:
        raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_id}' not found")
    return kb


async def knowledge_base_access_predicate(
    current_user: Auth0User, *, table_alias: str = "k"
) -> tuple[str, dict[str, str]]:
    """SQL predicate fragment for catalog/list queries using the same read policy."""
    if await _is_tenant_admin(current_user):
        return "", {}
    return (
        f" AND ({table_alias}.is_public = true OR {table_alias}.created_by_user_id = :current_user_id)",
        {"current_user_id": current_user.auth0_user_id},
    )


async def resolve_history_for_rewrite(
    *,
    conversation_id: str | None,
    enable_query_rewrite: bool,
    user_id: str | None = None,
) -> list[dict[str, Any]] | None:
    """Fetch recent turns for conversation-aware KB query rewriting.

    Returns None when the caller didn't opt in (`enable_query_rewrite=False`
    or no `conversation_id`). When opted in, a missing/inaccessible
    conversation degrades silently to "no history" — the KB search itself
    shouldn't 404 because an optional enrichment can't find its context.
    """
    if not enable_query_rewrite or not conversation_id:
        return None
    if not await verify_conversation_access(conversation_id, user_id):
        logger.warning(
            f"Query rewrite requested against inaccessible conversation_id={conversation_id!r}; skipping rewrite"
        )
        return None
    return await ConversationService.recent_history_for_rewrite(conversation_id)


async def ensure_kb_connected(kb: KnowledgeBase) -> None:
    """Open the vector DB connection without re-running source loading.

    Read paths (list / detail) only need metadata + chunk counts, never
    ``source.load()``. ``initialize(load_source=False)`` skips the work that
    would re-trigger enrichment for a fully-built KB.
    """
    if not kb._initialized:
        try:
            await kb.initialize(load_source=False)
        except (RuntimeError, OSError) as e:
            logger.warning(f"Could not connect KB '{kb.name}': {e}")


async def serialize_kb_summary(kb: KnowledgeBase) -> dict:
    """
    Produce a standard KB metadata dict with live stats for API list responses.

    Handles initialization, PGVector-aware file counting, and chunk counting.
    Callers can merge additional fields (e.g. ``agents``) onto the result.
    """
    await ensure_kb_connected(kb)
    stats = await kb.get_stats()

    file_count = 0
    try:
        if kb.vector_db_type == "pgvector" and kb._initialized:
            documents = await kb.vector_db.list_documents()
            file_count = len(documents)
        else:
            file_count = len(kb.source_paths) if kb.source_paths else 0
    except (RuntimeError, OSError):
        file_count = len(kb.source_paths) if kb.source_paths else 0

    entry = kb.to_dict()
    entry.pop("defaults", None)
    entry.update(
        {
            "id": kb.id,
            "file_count": file_count,
            "chunk_count": stats["total_chunks"],
            "created_at": stats["created_at"],
            "updated_at": stats["updated_at"],
            "is_public": kb.is_public,
            "created_by_user_id": kb.created_by_user_id,
        }
    )
    return entry


async def get_kb_from_database(kb_id: str) -> KnowledgeBase:
    """Load a knowledge base by id or name. Raises 404 if missing."""
    kb = await load_knowledge_base(kb_id)
    if not kb:
        raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_id}' not found")
    return kb


async def get_kb_by_name_from_database(name: str) -> KnowledgeBase | None:
    """
    Load a knowledge base by name from the database.

    Args:
        name: Knowledge base name

    Returns:
        KnowledgeBase instance or None if not found
    """
    return await load_knowledge_base_by_name(name)


async def list_kbs_from_database(
    limit: int = 100,
    kb_ids: list[str] | None = None,
) -> list[KnowledgeBase]:
    """
    List knowledge bases from the database, optionally filtered by IDs.

    Args:
        limit: Maximum number of KBs to return
        kb_ids: If provided, only load KBs with these IDs or names
    """
    return await list_knowledge_bases(limit=limit, kb_ids=kb_ids)
