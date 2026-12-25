"""Owner revocation and response boundaries; real KB lifecycle tests cover database convergence."""

from typing import Any
from unittest.mock import AsyncMock

import pytest

from agentflow_core.catalog_authoring import content_catalog_store as catalog_mixin_module
from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseOwnerError


class _Result:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row

    def scalars(self) -> list[str]:
        return []

    def mappings(self) -> "_Result":
        return self

    def first(self) -> dict[str, Any] | None:
        return self.row


class _Transaction:
    """``session.begin()``: commits on a clean exit, as the real transaction does."""

    def __init__(self, session) -> None:
        self._session = session

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is None:
            await self._session.commit()
        return False


class _Session:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row
        self.committed = False

    async def execute(self, _statement: Any, _params: dict[str, Any] | None = None) -> _Result:
        return _Result(self.row)

    async def commit(self) -> None:
        self.committed = True

    def begin(self) -> "_Transaction":
        return _Transaction(self)


class _SessionContext:
    def __init__(self, session: _Session) -> None:
        self.session = session

    async def __aenter__(self) -> _Session:
        return self.session

    async def __aexit__(self, *_exc_info: object) -> None:
        return None


class _Database:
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
            "owner_provider": "fabrikam",
            "owner_scope_type": "account",
            "owner_scope_id": "downtown",
        },
        {
            "id": "kb-1",
            "name": "Support",
            "available": False,
            "changed": False,
            "owner_provider": "fabrikam",
            "owner_scope_type": "account",
            "owner_scope_id": "downtown",
        },
        {
            "id": "kb-1",
            "name": "Support",
            "available": False,
            "changed": True,
            "owner_provider": None,
            "owner_scope_type": None,
            "owner_scope_id": None,
        },
        None,
    ],
)
async def test_set_knowledge_base_availability_commits_and_reports_change_state(
    row: dict[str, Any] | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    revoke = AsyncMock()
    monkeypatch.setattr(catalog_mixin_module, "revoke_runtime_snapshots_for_scope_in_session", revoke)
    session = _Session(row)

    result = await ContentCatalogStore(_Database(session)).set_db_knowledge_base_available("kb-1", False)

    expected = dict(row) if row else None
    if expected:
        expected.pop("owner_provider")
        expected.pop("owner_scope_type")
        expected.pop("owner_scope_id")
    assert result == expected
    assert session.committed is True
    if row and row["changed"] and row["owner_provider"]:
        revoke.assert_awaited_once_with(session, provider="fabrikam", scope_type="account", scope_id="downtown")
    else:
        revoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_partial_owner_tuple_fails_closed_before_commit() -> None:
    session = _Session(
        {
            "id": "kb-corrupt",
            "name": "Corrupt owner",
            "available": False,
            "changed": True,
            "owner_provider": "fabrikam",
            "owner_scope_type": "account",
            "owner_scope_id": None,
        }
    )

    with pytest.raises(KnowledgeBaseOwnerError, match="incomplete"):
        await ContentCatalogStore(_Database(session)).set_db_knowledge_base_available("kb-corrupt", False)

    assert session.committed is False
