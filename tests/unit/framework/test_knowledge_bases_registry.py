from types import SimpleNamespace
from typing import Any

import pytest

from framework.context.tool_context import clear_context
from framework.knowledge_bases import registry

pytestmark = pytest.mark.unit


class _Result:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows

    def all(self) -> list[SimpleNamespace]:
        return self._rows


class _Session:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self.rows = rows
        self.statements: list[Any] = []
        self.params: list[dict[str, str] | None] = []

    async def execute(self, statement: Any, params: dict[str, str] | None = None) -> _Result:
        self.statements.append(statement)
        self.params.append(params)
        return _Result(self.rows)


class _SessionContext:
    def __init__(self, session: _Session) -> None:
        self.session = session

    async def __aenter__(self) -> _Session:
        return self.session

    async def __aexit__(self, *_exc_info: object) -> None:
        return None


class _Db:
    def __init__(self, session: _Session) -> None:
        self.session = session

    def async_session_factory(self) -> _SessionContext:
        return _SessionContext(self.session)


def _row(kb_id: str, name: str, *, available: bool = True) -> SimpleNamespace:
    return SimpleNamespace(id=kb_id, name=name, description=None, available=available)


@pytest.mark.asyncio
async def test_agent_kb_registry_internal_listing_is_not_read_filtered():
    clear_context()
    session = _Session([_row("private-kb", "Private KB")])

    result = await registry.list_knowledge_bases(db=_Db(session), agent_id="agent-db-id")

    assert [kb.id for kb in result] == ["private-kb"]
    query = str(session.statements[0])
    assert "kb.available = true" in query
    assert "is_public" not in query
    assert "created_by_user_id" not in query
    assert session.params[0] == {"agent_id": "agent-db-id"}


@pytest.mark.asyncio
async def test_agent_kb_registry_preserves_availability_value():
    session = _Session([_row("disabled-kb", "Disabled KB", available=False)])

    result = await registry.list_knowledge_bases(db=_Db(session), agent_id="agent-db-id")

    assert result[0].available is False


@pytest.mark.asyncio
async def test_agent_kb_registry_user_facing_listing_applies_read_filter():
    session = _Session([_row("readable-kb", "Readable KB")])

    await registry.list_knowledge_bases(
        db=_Db(session),
        agent_id="agent-db-id",
        user_id="auth0|reader",
        enforce_read_policy=True,
    )

    query = str(session.statements[0])
    assert "kb.available = true" in query
    assert "kb.is_public = true OR kb.created_by_user_id = :user_id" in query
    assert session.params[0] == {"agent_id": "agent-db-id", "user_id": "auth0|reader"}


@pytest.mark.asyncio
async def test_agent_kb_registry_admin_listing_with_read_policy_is_unfiltered():
    session = _Session([_row("private-kb", "Private KB")])

    await registry.list_knowledge_bases(
        db=_Db(session),
        agent_id="agent-db-id",
        user_id="auth0|admin",
        include_private=True,
        enforce_read_policy=True,
    )

    query = str(session.statements[0])
    assert "is_public" not in query
    assert "created_by_user_id" not in query
    assert session.params[0] == {"agent_id": "agent-db-id"}


@pytest.mark.asyncio
async def test_agent_kb_registry_user_facing_listing_without_user_context_is_public_only():
    clear_context()
    session = _Session([_row("public-kb", "Public KB")])

    await registry.list_knowledge_bases(
        db=_Db(session),
        agent_id="agent-db-id",
        enforce_read_policy=True,
    )

    query = str(session.statements[0])
    assert "kb.available = true" in query
    assert "AND kb.is_public = true" in query
    assert "created_by_user_id" not in query
    assert session.params[0] == {"agent_id": "agent-db-id"}
