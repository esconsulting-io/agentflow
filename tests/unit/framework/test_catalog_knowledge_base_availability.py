from typing import Any

import pytest

from framework.database._catalog_mixin import _ContentCatalogMixin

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
        self.statement: Any = None
        self.params: dict[str, Any] | None = None
        self.committed = False

    async def execute(self, statement: Any, params: dict[str, Any]) -> _Result:
        self.statement = statement
        self.params = params
        return _Result(self.row)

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
        {"id": "kb-1", "name": "Support", "available": False, "changed": True},
        {"id": "kb-1", "name": "Support", "available": False, "changed": False},
        None,
    ],
)
async def test_set_knowledge_base_availability_commits_and_reports_change_state(
    row: dict[str, Any] | None,
) -> None:
    session = _Session(row)

    result = await _Database(session).set_db_knowledge_base_available("kb-1", False)

    assert result == row
    assert session.params == {"id": "kb-1", "available": False}
    assert session.committed is True
    query = str(session.statement)
    assert "FOR UPDATE" in query
    assert "target.available IS DISTINCT FROM :available" in query
    assert "updated_at = CURRENT_TIMESTAMP" in query
    assert "false AS changed" in query
