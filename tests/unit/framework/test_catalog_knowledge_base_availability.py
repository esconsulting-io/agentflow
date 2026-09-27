from typing import Any

import pytest

from framework.database._catalog_mixin import _ContentCatalogMixin
from framework.knowledge.scope_policy import KnowledgeBaseOwnerError

pytestmark = pytest.mark.unit


class _Result:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row

    def mappings(self) -> "_Result":
        return self

    def first(self) -> dict[str, Any] | None:
        return self.row


class _Session:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row
        self.statements: list[Any] = []
        self.params: dict[str, Any] | None = None
        self.committed = False

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _Result:
        self.statements.append(statement)
        if params is not None:
            self.params = params
            return _Result(self.row)
        return _Result(None)

    async def commit(self) -> None:
        self.committed = True


class _SessionContext:
    def __init__(self, session: _Session) -> None:
        self.session = session

    async def __aenter__(self) -> _Session:
        return self.session

    async def __aexit__(self, *_exc_info: object) -> None:
        return None


class _Database(_ContentCatalogMixin):
    def __init__(self, session: _Session) -> None:
        self.async_session_factory = lambda: _SessionContext(session)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row",
    [
        {
            "id": "kb-1",
            "name": "Support",
            "available": False,
            "changed": True,
            "owner_provider": "xplor",
            "owner_scope_type": "account",
            "owner_scope_id": "downtown",
        },
        {
            "id": "kb-1",
            "name": "Support",
            "available": False,
            "changed": False,
            "owner_provider": "xplor",
            "owner_scope_type": "account",
            "owner_scope_id": "downtown",
        },
        {
            "id": "kb-1",
            "name": "Support",
            "available": False,
            "changed": False,
            "owner_provider": None,
            "owner_scope_type": None,
            "owner_scope_id": None,
        },
        None,
    ],
)
async def test_set_knowledge_base_availability_commits_and_reports_change_state(
    row: dict[str, Any] | None,
) -> None:
    session = _Session(row)

    result = await _Database(session).set_db_knowledge_base_available("kb-1", False)

    expected = dict(row) if row else None
    if expected:
        expected.pop("owner_provider")
        expected.pop("owner_scope_type")
        expected.pop("owner_scope_id")
    assert result == expected
    assert session.params == {"id": "kb-1", "available": False}
    assert session.committed is True
    query = str(session.statements[0])
    assert "FOR UPDATE" in query
    assert "target.available IS DISTINCT FROM :available" in query
    assert "updated_at = CURRENT_TIMESTAMP" in query
    assert "false AS changed" in query
    if row and row["changed"] and row["owner_provider"]:
        assert any("runtime_session_scope_members" in str(statement) for statement in session.statements[1:])
    else:
        assert len(session.statements) == 1


@pytest.mark.asyncio
async def test_ownerless_availability_change_has_no_runtime_authority_to_revoke() -> None:
    session = _Session(
        {
            "id": "kb-ownerless",
            "name": "Quarantined",
            "available": False,
            "changed": True,
            "owner_provider": None,
            "owner_scope_type": None,
            "owner_scope_id": None,
        }
    )

    result = await _Database(session).set_db_knowledge_base_available("kb-ownerless", False)

    assert result == {
        "id": "kb-ownerless",
        "name": "Quarantined",
        "available": False,
        "changed": True,
    }
    assert len(session.statements) == 1


@pytest.mark.asyncio
async def test_partial_owner_tuple_fails_closed_before_commit() -> None:
    session = _Session(
        {
            "id": "kb-corrupt",
            "name": "Corrupt owner",
            "available": False,
            "changed": True,
            "owner_provider": "xplor",
            "owner_scope_type": "account",
            "owner_scope_id": None,
        }
    )

    with pytest.raises(KnowledgeBaseOwnerError, match="incomplete"):
        await _Database(session).set_db_knowledge_base_available("kb-corrupt", False)

    assert session.committed is False
