"""Session scopes (rulebook QRY-1): join a caller's session, or open and own one."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

import pytest

from framework.utils import db_session

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def _as_session(session: _Session) -> AsyncSession:
    return cast("AsyncSession", session)


class _Session:
    def __init__(self, *, in_transaction: bool = False) -> None:
        self._in_transaction = in_transaction
        self.events: list[str] = []

    def in_transaction(self) -> bool:
        return self._in_transaction

    async def __aenter__(self) -> _Session:
        self.events.append("open")
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self.events.append("close")

    def begin(self) -> _Transaction:
        return _Transaction(self)


class _Transaction:
    def __init__(self, session: _Session) -> None:
        self._session = session

    async def __aenter__(self) -> _Transaction:
        self._session.events.append("begin")
        return self

    async def __aexit__(self, exc_type: Any, *_rest: Any) -> None:
        self._session.events.append("rollback" if exc_type else "commit")


class _Database:
    def __init__(self) -> None:
        self.opened: list[_Session] = []

    def async_session_factory(self) -> _Session:
        session = _Session()
        self.opened.append(session)
        return session


@pytest.mark.asyncio
async def test_a_read_scope_joins_the_callers_session_and_opens_one_only_when_none_is_given():
    db = _Database()
    caller = _Session()

    async with db_session.session_scope(db, _as_session(caller)) as joined:
        assert joined is caller
    async with db_session.session_scope(db, None) as owned:
        assert owned is db.opened[0]

    assert caller.events == []
    assert db.opened[0].events == ["open", "close"]


@pytest.mark.asyncio
async def test_an_owned_write_commits_on_success_and_rolls_back_on_error():
    db = _Database()

    async with db_session.write_scope(db, None):
        pass
    with pytest.raises(ValueError):
        async with db_session.write_scope(db, None):
            raise ValueError("boom")

    assert [s.events for s in db.opened] == [
        ["open", "begin", "commit", "close"],
        ["open", "begin", "rollback", "close"],
    ]


@pytest.mark.asyncio
async def test_a_joined_write_leaves_the_callers_transaction_alone():
    db = _Database()
    caller = _Session(in_transaction=True)

    async with db_session.write_scope(db, _as_session(caller)) as joined:
        assert joined is caller

    assert caller.events == []
    assert db.opened == []


@pytest.mark.asyncio
async def test_a_write_refuses_to_join_a_session_with_no_open_transaction():
    """Fails when a joined write could run outside any transaction and leave its commit to nobody."""
    with pytest.raises(RuntimeError, match="no open transaction"):
        async with db_session.write_scope(_Database(), _as_session(_Session())):
            pass
    from framework.database import connection

    with pytest.raises(RuntimeError, match="no open transaction"):
        async with connection.tenant_write_scope(_as_session(_Session())):
            pass


@pytest.mark.asyncio
async def test_the_tenant_scopes_open_through_the_tenant_database(monkeypatch):
    from framework.database import connection

    db = _Database()

    async def current_tenant_database() -> _Database:
        return db

    monkeypatch.setattr(connection, "get_database", current_tenant_database)
    caller = _Session(in_transaction=True)

    async with connection.tenant_session_scope(_as_session(caller)) as joined:
        assert joined is caller
    async with connection.tenant_session_scope(None):
        pass
    async with connection.tenant_write_scope(None):
        pass

    assert caller.events == []
    assert [s.events for s in db.opened] == [["open", "close"], ["open", "begin", "commit", "close"]]
