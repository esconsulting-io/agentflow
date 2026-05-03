"""Shared knowledge-base read-policy helpers."""

from collections.abc import Iterable
from typing import Any, TypeVar

KnowledgeBaseT = TypeVar("KnowledgeBaseT")


def can_read_knowledge_base(
    kb: Any,
    *,
    user_id: str | None,
    is_tenant_admin: bool = False,
) -> bool:
    """Return whether a tenant principal may read a KB object."""
    if is_tenant_admin:
        return True
    if bool(getattr(kb, "is_public", False)):
        return True
    created_by_user_id = getattr(kb, "created_by_user_id", None)
    return bool(user_id and created_by_user_id and created_by_user_id == user_id)


def filter_readable_knowledge_bases(
    knowledge_bases: Iterable[KnowledgeBaseT],
    *,
    user_id: str | None,
    is_tenant_admin: bool = False,
) -> list[KnowledgeBaseT]:
    """Filter loaded KB objects using the same owner/public/admin policy."""
    return [
        kb for kb in knowledge_bases if can_read_knowledge_base(kb, user_id=user_id, is_tenant_admin=is_tenant_admin)
    ]
