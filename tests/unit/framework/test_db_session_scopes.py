"""Session scopes (rulebook QRY-1): join a caller's session, or open and own one."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

import pytest

from agentflow_core.utils import db_session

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
    from agentflow_core.database import connection

    with pytest.raises(RuntimeError, match="no open transaction"):
        async with connection.tenant_write_scope(_as_session(_Session())):
            pass


@pytest.mark.asyncio
async def test_the_tenant_scopes_open_through_the_tenant_database(monkeypatch):
    from agentflow_core.database import connection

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


class _WorkSession:
    """Writes autobegin a transaction; closing with one still open rolls it back."""

    def __init__(self, store: list[str]) -> None:
        self._store = store
        self._pending: list[str] = []

    def in_transaction(self) -> bool:
        return bool(self._pending)

    async def write(self, value: str) -> None:
        self._pending.append(value)

    async def commit(self) -> None:
        self._store.extend(self._pending)
        self._pending.clear()

    async def __aenter__(self) -> _WorkSession:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self._pending.clear()


class _WorkDatabase:
    def __init__(self) -> None:
        self.committed: list[str] = []
        self.sessions = 0

    def async_session_factory(self) -> _WorkSession:
        self.sessions += 1
        return _WorkSession(self.committed)


@pytest.mark.asyncio
async def test_per_item_transactions_roll_back_a_failing_item_alone():
    """Fails when one item's error undoes an item that already committed, or its own writes leak into the store."""
    db = _WorkDatabase()

    async def work(item: str, session: Any) -> str:
        await session.write(f"{item}:first")
        if item == "multi":
            await session.commit()
            await session.write(f"{item}:second")
        if item == "bad":
            raise ValueError("bad item")
        return item

    results: list[str] = []
    with pytest.raises(ValueError, match="bad item"):
        async for result in db_session.per_item_transactions(db, ["ok", "multi", "bad", "never"], work):
            results.append(result)

    assert results == ["ok", "multi"]
    assert db.committed == ["ok:first", "multi:first", "multi:second"]
    assert db.sessions == 3
