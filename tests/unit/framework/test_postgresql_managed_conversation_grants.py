"""Query-shape tests for managed conversation grant reconciliation."""

import json
from types import TracebackType

from agentflow_core.database.base import ConversationGrantData
from agentflow_core.database.conversation_grant_store import ConversationGrantStore, conversation_grant_id
from tests.utils.postgresql_helpers import make_postgresql_db


class _TransactionContext:
    def __init__(self, session: "_RecordingSession") -> None:
        self._session = session

    async def __aenter__(self) -> None:
        self._session.transaction_entries += 1

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        self._session.transaction_exits += 1
        return False


class _RecordingSession:
    def __init__(self) -> None:
        self.executes: list[tuple[str, dict[str, object]]] = []
        self.transaction_entries = 0
        self.transaction_exits = 0

    def begin(self) -> _TransactionContext:
        return _TransactionContext(self)

    async def execute(self, statement: object, params: dict[str, object] | None = None) -> None:
        self.executes.append((str(statement), params or {}))


class _SessionContext:
    def __init__(self, session: _RecordingSession) -> None:
        self._session = session

    async def __aenter__(self) -> _RecordingSession:
        return self._session

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        return False


async def test_reconcile_managed_conversation_grants_uses_two_set_based_statements_in_one_transaction() -> None:
    database = make_postgresql_db()
    session = _RecordingSession()
    database.async_session_factory = lambda: _SessionContext(session)

    await ConversationGrantStore(database).reconcile_managed_conversation_grants(
        "conv_query_shape",
        [
            ConversationGrantData(
                conversation_id="conv_query_shape",
                grantee_type="user",
                grantee_id="auth0|managed",
                access_level="editor",
                grant_source="conversation_access_share",
            )
        ],
        managed_sources={"conversation_access_visibility", "conversation_access_share"},
    )

    assert session.transaction_entries == 1
    assert session.transaction_exits == 1
    assert len(session.executes) == 2
    lock_sql, lock_params = session.executes[0]
    reconcile_sql, reconcile_params = session.executes[1]
    assert "FOR UPDATE" in lock_sql
    assert lock_params == {}
    assert "UPDATE conversation_grants AS stored" in reconcile_sql
    assert "INSERT INTO conversation_grants" in reconcile_sql
    assert "ON CONFLICT (id) DO UPDATE" in reconcile_sql
    assert ") IS DISTINCT FROM ROW(" in reconcile_sql
    assert reconcile_params["conversation_id"] == "conv_query_shape"
    assert reconcile_params["managed_sources"] == [
        "conversation_access_share",
        "conversation_access_visibility",
    ]
    assert json.loads(str(reconcile_params["desired_grants_json"])) == [
        {
            "id": conversation_grant_id("conv_query_shape", "user", "auth0|managed"),
            "grantee_type": "user",
            "grantee_id": "auth0|managed",
            "access_level": "editor",
            "grant_source": "conversation_access_share",
            "granted_by_user_id": None,
            "created_at": None,
            "updated_at": None,
        }
    ]
