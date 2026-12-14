from __future__ import annotations

from typing import Any

from framework.services.conversation_root_turn_service import conversation_run_store
from tests.utils.postgresql_helpers import compile_postgresql_sql, make_postgresql_db


class _EmptyResult:
    def scalars(self) -> _EmptyResult:
        return self

    def all(self) -> list[Any]:
        return []


class _CapturingSession:
    statement: Any = None

    async def execute(self, statement: Any) -> _EmptyResult:
        self.statement = statement
        return _EmptyResult()


class _SessionContext:
    def __init__(self, session: _CapturingSession) -> None:
        self.session = session

    async def __aenter__(self) -> _CapturingSession:
        return self.session

    async def __aexit__(self, *_args: object) -> None:
        return None


async def test_list_conversation_runs_filters_to_exact_saved_message_ids() -> None:
    database = make_postgresql_db()
    session = _CapturingSession()
    database._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await conversation_run_store(database).list_conversation_runs(
        "conv_lane",
        message_ids=("labmsg_one_0", "labmsg_two_0"),
        limit=2,
    )

    sql = compile_postgresql_sql(session.statement)
    assert "conversation_runs.conversation_id = 'conv_lane'" in sql
    assert "conversation_runs.message_id IN ('labmsg_one_0', 'labmsg_two_0')" in sql
