"""The SQL read-policy predicate must stay equivalent to the Python policy.

`read_policy_sql_predicate` is the single SQL source for the admin/public/owner
read policy consumed by both `framework/knowledge_bases/registry.py` and
`app/endpoints/knowledge_bases/authorization.py`. These tests execute the fragment
against a real (in-memory) database and compare row-for-row with
`can_read_knowledge_base` so any drift between the two forms fails loudly.
"""

from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from framework.knowledge.access_policy import can_read_knowledge_base, read_policy_sql_predicate

pytestmark = pytest.mark.unit

_ADMIN = "auth0|admin"
_OWNER = "auth0|owner"
_OTHER = "auth0|other"

_KBS = [
    # (id, is_public, created_by_user_id)
    ("kb-public", True, _OWNER),
    ("kb-owner-private", False, _OWNER),
    ("kb-other-private", False, _OTHER),
    ("kb-orphan-private", False, None),
]


def _sql_visible_kb_ids(*, user_id: str | None, is_tenant_admin: bool) -> set[str]:
    clause, params = read_policy_sql_predicate(
        table_alias="kb",
        user_id=user_id,
        is_tenant_admin=is_tenant_admin,
    )
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE knowledge_bases (id TEXT, is_public BOOLEAN, created_by_user_id TEXT)"))
        for kb_id, is_public, created_by in _KBS:
            conn.execute(
                sa.text("INSERT INTO knowledge_bases VALUES (:id, :is_public, :created_by)"),
                {"id": kb_id, "is_public": is_public, "created_by": created_by},
            )
        rows = conn.execute(
            sa.text(f"SELECT kb.id FROM knowledge_bases kb WHERE 1=1{clause}"),
            params,
        ).scalars()
        return set(rows)


@pytest.mark.parametrize(
    ("user_id", "is_tenant_admin"),
    [
        (_ADMIN, True),
        (_OWNER, False),
        (_OTHER, False),
        (None, False),
    ],
    ids=["admin", "owner", "other", "anonymous"],
)
def test_sql_predicate_matches_python_read_policy(user_id: str | None, is_tenant_admin: bool):
    expected = {
        kb_id
        for kb_id, is_public, created_by in _KBS
        if can_read_knowledge_base(
            SimpleNamespace(is_public=is_public, created_by_user_id=created_by),
            user_id=user_id,
            is_tenant_admin=is_tenant_admin,
        )
    }

    assert _sql_visible_kb_ids(user_id=user_id, is_tenant_admin=is_tenant_admin) == expected


def test_admin_predicate_is_empty_and_owner_predicate_binds_user_id():
    assert read_policy_sql_predicate(table_alias="kb", user_id=_ADMIN, is_tenant_admin=True) == ("", {})
    clause, params = read_policy_sql_predicate(table_alias="k", user_id=_OWNER, is_tenant_admin=False)
    assert clause == " AND (k.is_public = true OR k.created_by_user_id = :user_id)"
    assert params == {"user_id": _OWNER}
    assert read_policy_sql_predicate(table_alias="k", user_id=None, is_tenant_admin=False) == (
        " AND k.is_public = true",
        {},
    )
