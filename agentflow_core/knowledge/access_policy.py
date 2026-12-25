"""Knowledge-base read and write rules for tenant principals."""

from typing import Protocol


class KnowledgeBaseReadSubject(Protocol):
    """The persisted KB fields the read rule consults."""

    @property
    def is_public(self) -> bool: ...

    @property
    def created_by_user_id(self) -> str | None: ...


def can_read_knowledge_base(
    kb: KnowledgeBaseReadSubject,
    *,
    user_id: str | None,
    is_tenant_admin: bool = False,
) -> bool:
    """Return whether a tenant principal may read a KB: tenant admins, public KBs, and the creator."""
    if is_tenant_admin or kb.is_public:
        return True
    return user_id is not None and kb.created_by_user_id is not None and kb.created_by_user_id == user_id


def can_write_knowledge_base(*, created_by_user_id: str | None, user_id: str, is_tenant_admin: bool) -> bool:
    """Return whether a tenant principal may change a KB: its creator or a tenant admin."""
    return is_tenant_admin or (created_by_user_id is not None and created_by_user_id == user_id)


def read_policy_sql_predicate(
    *,
    table_alias: str,
    user_id: str | None,
    is_tenant_admin: bool = False,
) -> tuple[str, dict[str, str]]:
    """SQL fragment + bind params applying the admin/public/owner read policy.

    The fragment starts with `` AND `` so callers append it to an existing
    ``WHERE`` clause, and the owner form binds ``:user_id`` — merge the
    returned params into the statement's params and keep that bind name free.
    Admins get an empty fragment (no filtering). This is the single SQL form
    of :func:`can_read_knowledge_base` — keep them equivalent.
    """
    if is_tenant_admin:
        return "", {}
    if user_id:
        return (
            f" AND ({table_alias}.is_public = true OR {table_alias}.created_by_user_id = :user_id)",
            {"user_id": user_id},
        )
    return f" AND {table_alias}.is_public = true", {}
